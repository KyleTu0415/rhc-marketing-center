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


def split_contact_values(text: str) -> list:
    """联系方式按分号拆开。已有单值不含分号时，结果仍是这一项。"""
    return [part.strip() for part in str(text or "").split(";") if part.strip()]


def index_contact_emails(rows, email_field: str, id_field: str = "record_id") -> dict:
    """把「a@x.com; b@x.com」拆成两个键，都指向同一条记录。"""
    index = {}
    for row in rows or []:
        row = row or {}
        rid = str(row.get(id_field) or "").strip()
        if not rid:
            continue
        for part in split_contact_values(row.get(email_field) or ""):
            key = part.lower()
            if "@" not in key:
                continue
            index[key] = rid
    return index


def matching_customer(email_blob: str, customers, email_field: str = "email"):
    """去重：拆开后只要有一个邮箱相同，就算已有客户。"""
    wanted = {
        part.lower()
        for part in split_contact_values(email_blob)
        if "@" in part
    }
    if not wanted:
        return None
    for customer in customers or []:
        stored = split_contact_values((customer or {}).get(email_field) or "")
        if any(part.lower() in wanted for part in stored if "@" in part):
            return customer
    return None


def customer_email_from_lead(lead: dict) -> str:
    """转客户时写入线索上的整段邮箱，不截成第一个，也不套自动补全上限。"""
    return str((lead or {}).get("联系邮箱") or "").strip()


def associate_by_sender(sender: str, lead_by_email: dict, cust_by_email: dict) -> tuple[str, str]:
    """只按发件人整段相等关联。抄送不参与。"""
    key = (sender or "").strip().lower()
    if not key:
        return "", ""
    return (
        str((lead_by_email or {}).get(key) or ""),
        str((cust_by_email or {}).get(key) or ""),
    )


def index_sent_recipients(rows, recipient_field: str, lead_field: str = "",
                          customer_field: str = "") -> tuple[dict, dict]:
    """发信记录里的每个收件地址都指向该次发送关联的线索或客户。"""
    lead_index = {}
    cust_index = {}
    for row in rows or []:
        row = row or {}
        lead_id = str(row.get(lead_field) or "").strip() if lead_field else ""
        cust_id = str(row.get(customer_field) or "").strip() if customer_field else ""
        if not lead_id and not cust_id:
            continue
        for part in _split_stored(row.get(recipient_field) or ""):
            key = part.lower()
            if "@" not in key:
                continue
            if lead_id and key not in lead_index:
                lead_index[key] = lead_id
            if cust_id and key not in cust_index:
                cust_index[key] = cust_id
    return lead_index, cust_index


def merge_email_index(base: dict, extra: dict) -> dict:
    """已有索引优先。发信记录只补客户资料里还没有的收件地址。"""
    merged = dict(base or {})
    for key, rid in (extra or {}).items():
        if key and rid and key not in merged:
            merged[key] = rid
    return merged


def outbound_stored_recipient(to_addr: str, cc: str = "") -> str:
    """发信留痕记下全部收件地址，英文逗号连接。抄送不写入收件人邮箱。"""
    del cc
    found = []
    seen = set()
    for part in _split_stored(to_addr):
        key = part.lower()
        if "@" not in key or key in seen:
            continue
        seen.add(key)
        found.append(part)
    return ",".join(found)
