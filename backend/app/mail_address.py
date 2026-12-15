"""收件人地址的纯整理。不连 IMAP，不读飞书，不发信。"""

from email.utils import getaddresses


def _header_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item or "") for item in value]
    return [str(value)]


def _split_stored(raw: str) -> list:
    text = str(raw or "").replace("，", ",")
    return [part.strip() for part in text.split(",") if part.strip()]


def address_in_list(raw: str, address: str) -> bool:
    mine = (address or "").strip().lower()
    if not mine:
        return False
    return any(part.lower() == mine for part in _split_stored(raw))


def inbox_recipient_field(to_header, cc_header, inbox_address: str) -> str:
    """To 和 Cc 的全部邮箱，小写去重，并用英文逗号连接。

    信是从当前绑定邮箱的 INBOX 取出的，所以这个地址必须在结果里。
    """
    found = []
    seen = set()
    pairs = getaddresses(_header_list(to_header) + _header_list(cc_header))
    for _name, addr in pairs:
        email_addr = (addr or "").strip().lower()
        if "@" not in email_addr or email_addr in seen:
            continue
        seen.add(email_addr)
        found.append(email_addr)
    inbox = (inbox_address or "").strip().lower()
    if inbox and "@" in inbox and inbox not in seen:
        found.append(inbox)
    return ",".join(found)


def known_message_plan(prior: dict, inbox_address: str) -> dict:
    """已有消息 ID：不新建。最多补收件人邮箱，方向和状态原样留下。"""
    prior = prior or {}
    current = prior.get("to")
    if current is None:
        current = prior.get("收件人邮箱") or ""
    return {
        "create": False,
        "update": existing_inbox_update(current, inbox_address),
        "direction": prior.get("direction") if prior.get("direction") is not None else prior.get("方向"),
        "status": prior.get("status") if prior.get("status") is not None else prior.get("状态"),
    }


def existing_inbox_update(current_to: str, inbox_address: str) -> dict | None:
    """消息已存在时只补绑定邮箱。已包含则不写。返回值只有「收件人邮箱」。"""
    inbox = (inbox_address or "").strip().lower()
    if not inbox or address_in_list(current_to, inbox):
        return None
    text = str(current_to or "").strip().strip(",")
    recipients = inbox if not text else text + "," + inbox
    return {"收件人邮箱": recipients}


def mail_visible(sender: str, recipients: str, address: str) -> bool:
    """发件人是绑定邮箱，或收件人邮箱字段里已有这个地址。"""
    mine = (address or "").strip().lower()
    if not mine:
        return False
    if (sender or "").strip().lower() == mine:
        return True
    return address_in_list(recipients, mine)


def associate_by_sender(sender: str, lead_by_email: dict, cust_by_email: dict) -> tuple[str, str]:
    """只按发件人整段相等关联。抄送不参与。"""
    key = (sender or "").strip().lower()
    if not key:
        return "", ""
    return (
        str((lead_by_email or {}).get(key) or ""),
        str((cust_by_email or {}).get(key) or ""),
    )


def outbound_stored_recipient(to_addr: str, cc: str = "") -> str:
    """发信落库只记主收件人。cc 不写入收件人邮箱。"""
    del cc
    return (to_addr or "").strip()
