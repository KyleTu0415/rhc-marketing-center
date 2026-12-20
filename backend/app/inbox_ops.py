"""收件箱关联、保存后自动识别和无关邮件清理。不连飞书，不连 IMAP，不发信。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from app.mail_address import associate_by_sender, mail_visible, split_contact_values

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
CONTACT_JOIN = "; "
UNRELATED_KEEP_DAYS = 15
CST = timezone(timedelta(hours=8))
DELETED_IDS_KEY = "inbox_deleted_message_ids"


def person_key(value) -> str:
    return "".join(str(value or "").split()).casefold()


def sender_address(raw: str) -> str:
    text = str(raw or "").strip()
    matched = parseaddr(text)[1].strip()
    return (matched or text).strip().lower()


def valid_contact_email(addr: str) -> bool:
    return bool(EMAIL_RE.fullmatch(str(addr or "").strip()))


def mail_kind(mail: dict) -> str:
    mail = mail or {}
    sender = sender_address(mail.get("from") or mail.get("发件人邮箱") or "")
    if sender.endswith("@rhcmed.com"):
        return "internal"
    lead_id = str(mail.get("lead_id") or mail.get("关联线索") or "").strip()
    customer_id = str(mail.get("customer_id") or mail.get("关联客户") or "").strip()
    if lead_id or customer_id:
        return "customer"
    return "unrelated"


def is_inbound(mail: dict) -> bool:
    direction = str((mail or {}).get("direction") or (mail or {}).get("方向") or "").strip()
    return direction == "收件"


def mail_seen_by(mail: dict, address: str) -> bool:
    mail = mail or {}
    return mail_visible(mail.get("from") or "", mail.get("to") or "", address)


def append_contact_email(current: str, email: str) -> tuple[str, bool]:
    """已有相同邮箱时原样返回。多个邮箱用「; 」连接。"""
    addr = str(email or "").strip()
    parts = split_contact_values(current)
    if any(part.lower() == addr.lower() for part in parts):
        return str(current or "").strip(), False
    if not parts:
        return addr, True
    return CONTACT_JOIN.join(parts + [addr]), True


def email_owners(email: str, leads: list, customers: list) -> list[dict]:
    wanted = str(email or "").strip().lower()
    found = []
    if not wanted:
        return found
    for lead in leads or []:
        lead = lead or {}
        rid = str(lead.get("record_id") or "").strip()
        stored = split_contact_values(lead.get("联系邮箱") or "")
        if rid and any(part.lower() == wanted for part in stored):
            found.append({"kind": "lead", "record_id": rid})
    for customer in customers or []:
        customer = customer or {}
        rid = str(customer.get("record_id") or "").strip()
        stored = split_contact_values(customer.get("email") or customer.get("邮箱") or "")
        if rid and any(part.lower() == wanted for part in stored):
            found.append({"kind": "customer", "record_id": rid})
    return found


def email_belongs_elsewhere(email: str, leads: list, customers: list,
                            lead_id: str = "", customer_id: str = "") -> bool:
    lead_id = str(lead_id or "").strip()
    customer_id = str(customer_id or "").strip()
    for owner in email_owners(email, leads, customers):
        if owner["kind"] == "lead" and owner["record_id"] != lead_id:
            return True
        if owner["kind"] == "customer" and owner["record_id"] != customer_id:
            return True
    return False


def lead_linkable(lead: dict, user_name: str) -> bool:
    """与邮件助手客户下拉一致：当前账号认领且跟进中。"""
    lead = lead or {}
    if str(lead.get("状态") or "").strip() != "跟进中":
        return False
    if str(lead.get("认领状态") or "").strip() != "已认领":
        return False
    mine = person_key(user_name)
    return bool(mine) and person_key(lead.get("认领人")) == mine


def subject_is_reply(subject: str) -> bool:
    return str(subject or "").lstrip().lower().startswith("re:")


def parse_mail_time(raw: str):
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CST)
        except ValueError:
            continue
    return None


def unrelated_expired(mail: dict, now: datetime | None = None) -> bool:
    if mail_kind(mail) != "unrelated" or not is_inbound(mail):
        return False
    stamped = parse_mail_time((mail or {}).get("time") or (mail or {}).get("时间") or "")
    if stamped is None:
        return False
    current = now or datetime.now(CST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=CST)
    return current - stamped >= timedelta(days=UNRELATED_KEEP_DAYS)


def remember_message_id(existing: list, message_id: str) -> list:
    mid = str(message_id or "").strip()
    out = []
    seen = set()
    for item in existing or []:
        key = str(item or "").strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    if mid and mid not in seen:
        out.append(mid)
    return out


def should_skip_sync(message_id: str, existing_ids, deleted_ids) -> bool:
    mid = str(message_id or "").strip()
    if not mid:
        return False
    return mid in set(existing_ids or []) or mid in set(deleted_ids or [])


def link_decision(
    *,
    mail: dict | None,
    address: str,
    role: str,
    user_name: str,
    lead: dict | None = None,
    customer: dict | None = None,
    leads: list | None = None,
    customers: list | None = None,
) -> dict:
    """判断一封无关邮件能否关联到指定线索或客户档案。不写库。"""
    if str(role or "").strip().lower() == "viewer":
        return {"ok": False, "status": 403, "message": "观察者只读"}
    if not mail or not mail_seen_by(mail, address) or not is_inbound(mail):
        return {"ok": False, "status": 404, "message": "邮件不存在"}
    kind = mail_kind(mail)
    if kind == "internal":
        return {"ok": False, "status": 400, "message": "内部邮件不能关联客户"}
    if kind != "unrelated":
        return {"ok": False, "status": 400, "message": "只能关联无关邮件"}
    sender = sender_address(mail.get("from") or "")
    if not valid_contact_email(sender):
        return {"ok": False, "status": 400, "message": "联系邮箱格式不正确，请检查"}
    lead_id = str((lead or {}).get("record_id") or "").strip()
    customer_id = str((customer or {}).get("record_id") or "").strip()
    if bool(lead_id) == bool(customer_id):
        return {"ok": False, "status": 400, "message": "请选择一个已有客户"}
    if lead_id and not lead_linkable(lead or {}, user_name):
        return {"ok": False, "status": 403, "message": "只能关联当前账号有权跟进的记录"}
    if email_belongs_elsewhere(sender, leads or [], customers or [], lead_id, customer_id):
        return {"ok": False, "status": 409, "message": "这个邮箱已属于其他客户"}
    if lead_id:
        current = str((lead or {}).get("联系邮箱") or "")
        packed, changed = append_contact_email(current, sender)
        email_field = "联系邮箱"
    else:
        current = str((customer or {}).get("email") or (customer or {}).get("邮箱") or "")
        packed, changed = append_contact_email(current, sender)
        email_field = "邮箱"
    reply = subject_is_reply(mail.get("subject") or "")
    return {
        "ok": True,
        "status": 200,
        "message": "",
        "lead_id": lead_id,
        "customer_id": customer_id,
        "email_field": email_field,
        "email_value": packed,
        "email_changed": changed,
        "mark_reply": bool(reply and lead_id),
        "mail_status": "已回复" if reply else "已收件",
    }


def reidentify_saved_mails(mails: list, address: str, lead_by_email: dict, cust_by_email: dict) -> dict:
    """保存客户资料后识别一次。只改仍是无关的可见收件，已关联和内部邮件保持原样。"""
    updated = []
    processed = linked = 0
    for mail in mails or []:
        item = dict(mail or {})
        plan = reidentify_decision(item, address, lead_by_email, cust_by_email)
        if plan.get("process"):
            processed += 1
            if plan.get("linked"):
                item["lead_id"] = plan.get("lead_id") or ""
                item["customer_id"] = plan.get("customer_id") or ""
                item["status"] = plan.get("mail_status") or "已收件"
                linked += 1
        updated.append(item)
    return {"mails": updated, "processed": processed, "linked": linked}


def reidentify_decision(mail: dict, address: str, lead_by_email: dict, cust_by_email: dict) -> dict:
    """只处理看得到的无关收件。对不上则保持无关。"""
    if not mail or not mail_seen_by(mail, address) or not is_inbound(mail):
        return {"process": False, "linked": False}
    if mail_kind(mail) != "unrelated":
        return {"process": False, "linked": False}
    sender = sender_address(mail.get("from") or "")
    lead_id, customer_id = associate_by_sender(sender, lead_by_email, cust_by_email)
    if not lead_id and not customer_id:
        return {"process": True, "linked": False, "lead_id": "", "customer_id": ""}
    reply = subject_is_reply(mail.get("subject") or "")
    return {
        "process": True,
        "linked": True,
        "lead_id": lead_id,
        "customer_id": customer_id,
        "mark_reply": bool(reply and lead_id),
        "mail_status": "已回复" if reply else "已收件",
    }


def cleanup_candidates(mails: list, now: datetime | None = None) -> list:
    return [mail for mail in (mails or []) if unrelated_expired(mail, now)]
