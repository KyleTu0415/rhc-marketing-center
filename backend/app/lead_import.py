# -*- coding: utf-8 -*-
"""文件导入：解析 Excel / Word / PDF，抽出客户行。不访问飞书，不写线索。"""

from __future__ import annotations

import io
import json
import re
import zipfile
from xml.etree import ElementTree as ET

IMPORT_SOURCE = "文件导入"
ADMIN_HOLD = "admin"
MAX_IMPORT_ROWS = 200
MAX_IMPORT_BYTES = 8 * 1024 * 1024
CUSTOM_TAG = "__custom__"  # 自定义规则的目标值：该列按「自由标签」处理，键＝列头名

_HEADER_ALIASES = {
    "company": ("公司名", "公司名称", "公司", "公司/机构", "机构", "客户", "客户名称", "企业", "企业名称",
                "company", "company name", "organization", "organisation", "name"),
    "website": ("官网", "网站", "网址", "公司官网", "website", "web", "url", "site", "homepage"),
    "region": ("地区", "国家", "市场", "区域", "region", "country", "market", "location"),
    "email": ("邮箱", "邮件", "电子邮箱", "联系邮箱", "email", "e-mail", "mail"),
    "phone": ("电话", "手机", "联系电话", "phone", "tel", "telephone", "mobile", "whatsapp"),
    "linkedin": ("linkedin", "领英", "linkedin url", "linkedin链接"),
    "decision_maker": ("决策人", "联系人", "负责人", "decision maker", "contact", "contact person"),
}

_EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
_URL_RE = re.compile(r"(https?://[^\s<>\"']+|www\.[^\s<>\"']+)", re.I)
_PHONE_RE = re.compile(r"(?:\+?\d[\d\-\s().]{6,}\d)")
_LINKEDIN_RE = re.compile(r"(?:https?://)?(?:[\w.]+\.)?linkedin\.com/[^\s<>\"']+", re.I)
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def builtin_header_aliases():
    """内置表头别名清单（只读），供配置页展示「哪些列头已能自动认出」。"""
    return [{"field": key, "aliases": list(aliases)} for key, aliases in _HEADER_ALIASES.items()]


def empty_row():
    return {
        "company": "",
        "website": "",
        "region": "",
        "email": "",
        "phone": "",
        "linkedin": "",
        "decision_maker": "",
        "custom_tags": {},
    }


def normalize_header(value):
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def header_key(value, custom_rules=None):
    text = normalize_header(value)
    if not text:
        return ""
    # 1) 精确匹配白名单表头（最高优先级，规则不劫持标准字段）
    for key, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            if text == alias.casefold():
                return key
    # 2) 自定义规则（管理员明确指令，优先于内置的猜测性包含匹配）
    if custom_rules:
        target = custom_rules.get(text) or custom_rules.get(str(value or "").strip())
        if target in _HEADER_ALIASES or target == CUSTOM_TAG:
            return target
    # 3) 包含匹配：表头里含关键词就算该字段（吃下「代理商公司名称」「客户官网」「联系邮箱」等写法）。
    #    冲突时取最长命中（「客户官网链接」官网 2 字 vs 客户 2 字时，选命中更具体的字段），
    #    同长时按字段优先级：网站/邮箱/电话/领英/地区优先于公司，避免「客户」这类短词抢走长表头。
    _FIELD_PRIORITY = ["website", "email", "phone", "linkedin", "region", "decision_maker", "company"]
    best = ("", 0)  # (key, hit_len)
    for key in _FIELD_PRIORITY:
        for alias in _HEADER_ALIASES[key]:
            a = alias.casefold()
            if a in text and len(a) > best[1]:
                best = (key, len(a))
    return best[0]


def clean_cell(value):
    text = str(value or "").replace("\xa0", " ").strip()
    return re.sub(r"[ \t]+", " ", text)


def normalize_website(value):
    text = clean_cell(value)
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    if text.lower().startswith("www."):
        text = "https://" + text
    if "://" not in text and "." in text and " " not in text:
        text = "https://" + text
    return text.rstrip("/")


def row_has_customer(row):
    data = row or {}
    return bool(clean_cell(data.get("company")) or clean_cell(data.get("website"))
                or clean_cell(data.get("email")) or clean_cell(data.get("phone")))


def normalize_row(raw):
    row = empty_row()
    src = raw or {}
    row["company"] = clean_cell(src.get("company"))
    row["website"] = normalize_website(src.get("website"))
    row["region"] = clean_cell(src.get("region"))
    row["email"] = clean_cell(src.get("email"))
    row["phone"] = clean_cell(src.get("phone"))
    row["linkedin"] = clean_cell(src.get("linkedin"))
    row["decision_maker"] = clean_cell(src.get("decision_maker"))
    tags = src.get("custom_tags")
    if isinstance(tags, dict):
        clean = {}
        for k, v in tags.items():
            k2, v2 = clean_cell(k), clean_cell(v)
            if k2 and v2:
                clean[k2] = v2
        row["custom_tags"] = clean
    return row


def rows_from_table(table):
    """第一行能认出表头时按列映射，否则按常见顺序猜。"""
    return rows_from_table_ex(table)[0]


def rows_from_table_ex(table, custom_rules=None):
    """rows_from_table 的扩展版：额外返回列头识别元数据。

    返回 (rows, headers)：
    - headers: [{"name": 原始列头, "key": 标准 key 或 CUSTOM_TAG 或 "", "source": "builtin"/"rule"/""}]
      未识别的列头 key 为空串，预览时可让管理员当场映射。
    """
    grid = [[clean_cell(cell) for cell in (line or [])] for line in (table or [])]
    grid = [line for line in grid if any(line)]
    if not grid:
        return [], []
    keys = [header_key(cell, custom_rules) for cell in grid[0]]
    # 先按名义命中算 mapped（够 2 列就走表头映射路径）
    mapped = sum(1 for key in keys if key)
    rows = []
    if mapped >= 2 or (mapped == 1 and "company" in keys):
        # 同一字段被多列命中时的择列规则：
        # 精确匹配的列 > 包含匹配的列 > 更靠左的列。
        # 例：「客户来源」「公司名称」「代理商公司地址」都命中 company 时，
        # 取精确命中的「公司名称」列，避免「客户来源」的值（linkedin/展会）被当公司名。
        exact_keys = []
        for cell in grid[0]:
            text = normalize_header(cell)
            exact = ""
            if text:
                for key, aliases in _HEADER_ALIASES.items():
                    for alias in aliases:
                        if text == alias.casefold():
                            exact = key
                            break
                    if exact:
                        break
            exact_keys.append(exact)

        def pick_column(key, idx):
            # 该字段已被前面的列占用时，判断当前列是否更该拥有这个字段
            if key not in assigned:
                return True
            # 已有精确列，当前是包含列 → 不覆盖
            if assigned[key][1] == "exact" and exact_keys[idx] != key:
                return False
            # 已有包含列，当前是精确列 → 覆盖
            if assigned[key][1] == "contains" and exact_keys[idx] == key:
                return True
            return False

        def alias_rank(key, idx):
            """该列命中 key 时所用别名在白名单中的序位，越小越标准。"""
            text = normalize_header(grid[0][idx]) if idx < len(grid[0]) else ""
            aliases = _HEADER_ALIASES.get(key, ())
            if text:
                for rank, alias in enumerate(aliases):
                    if text == alias.casefold():
                        return rank
            return len(aliases)

        assigned = {}   # key -> (col_index, match_type)
        deduped_keys = [""] * len(keys)
        for index, key in enumerate(keys):
            if not key or key == CUSTOM_TAG:
                continue  # 自由标签列按列头名存键，天然不冲突，不参与择列
            mtype = "exact" if exact_keys[index] == key else "contains"
            if key not in assigned:
                assigned[key] = (index, mtype)
                deduped_keys[index] = key
            else:
                old_idx, old_type = assigned[key]
                # 精确列替换包含列
                if mtype == "exact" and old_type == "contains":
                    deduped_keys[old_idx] = ""
                    assigned[key] = (index, mtype)
                    deduped_keys[index] = key
                # 同为精确时按别名序位裁决：更标准的词优先。
                # 例：「区域」和「国家」都精确命中 region 时，取「国家」列
                elif mtype == "exact" and old_type == "exact" \
                        and alias_rank(key, index) < alias_rank(key, old_idx):
                    deduped_keys[old_idx] = ""
                    assigned[key] = (index, mtype)
                    deduped_keys[index] = key
                # 其余情况不覆盖

        for line in grid[1:]:
            item = empty_row()
            for index, key in enumerate(deduped_keys):
                if not key or index >= len(line):
                    continue
                item[key] = line[index]
            # 自由标签列：键＝列头名，值＝单元格（CUSTOM_TAG 不参与择列，天然不冲突）
            for index, key in enumerate(keys):
                if key == CUSTOM_TAG and index < len(line):
                    tag_name = clean_cell(grid[0][index])
                    tag_value = clean_cell(line[index])
                    if tag_name and tag_value:
                        item["custom_tags"][tag_name] = tag_value
            item = normalize_row(item)
            if row_has_customer(item):
                rows.append(item)
        # headers 按择列结果生成：名义命中但被更优列挤掉的 → key 为空（前端显示未识别/已丢弃）
        headers = []
        for index, cell in enumerate(grid[0]):
            if index < len(keys) and keys[index] == CUSTOM_TAG:
                actual, source = CUSTOM_TAG, "rule"
            else:
                actual = deduped_keys[index] if index < len(deduped_keys) else ""
                source = "builtin" if header_key(cell) == actual and actual else ("rule" if actual else "")
            headers.append({"name": str(cell or ""), "key": actual, "source": source})
        return rows[:MAX_IMPORT_ROWS], headers
    for line in grid:
        item = empty_row()
        if line:
            item["company"] = line[0]
        if len(line) > 1:
            item["website"] = line[1]
        if len(line) > 2:
            item["region"] = line[2]
        if len(line) > 3:
            item["email"] = line[3]
        if len(line) > 4:
            item["phone"] = line[4]
        if len(line) > 5:
            item["linkedin"] = line[5]
        if len(line) > 6:
            item["decision_maker"] = line[6]
        item = normalize_row(item)
        if row_has_customer(item) and header_key(item["company"]) != "company":
            rows.append(item)
    return rows[:MAX_IMPORT_ROWS], []


def _col_index(cell_ref):
    letters = "".join(ch for ch in str(cell_ref or "") if ch.isalpha())
    number = 0
    for ch in letters:
        number = number * 26 + (ord(ch.upper()) - 64)
    return max(number - 1, 0)


def _xlsx_shared_strings(archive):
    try:
        raw = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(raw)
    values = []
    for item in root.findall("m:si", _NS):
        texts = [node.text or "" for node in item.findall(".//m:t", _NS)]
        values.append("".join(texts))
    return values


def _xlsx_cell_text(cell, shared):
    kind = cell.get("t")
    if kind == "inlineStr":
        texts = [node.text or "" for node in cell.findall(".//m:t", _NS)]
        return "".join(texts)
    value = cell.find("m:v", _NS)
    text = "" if value is None or value.text is None else value.text
    if kind == "s":
        try:
            return shared[int(text)]
        except (ValueError, IndexError):
            return ""
    return text


def parse_xlsx(data, custom_rules=None):
    archive = zipfile.ZipFile(io.BytesIO(data))
    shared = _xlsx_shared_strings(archive)
    sheet_name = "xl/worksheets/sheet1.xml"
    names = [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")]
    if names:
        sheet_name = sorted(names)[0]
    root = ET.fromstring(archive.read(sheet_name))
    table = []
    for row in root.findall("m:sheetData/m:row", _NS):
        cells = {}
        widest = -1
        for cell in row.findall("m:c", _NS):
            index = _col_index(cell.get("r"))
            cells[index] = _xlsx_cell_text(cell, shared)
            widest = max(widest, index)
        if widest < 0:
            continue
        table.append([cells.get(i, "") for i in range(widest + 1)])
    return rows_from_table_ex(table, custom_rules)


def parse_docx(data, custom_rules=None):
    archive = zipfile.ZipFile(io.BytesIO(data))
    root = ET.fromstring(archive.read("word/document.xml"))
    table = []
    for tbl in root.findall(".//w:tbl", _W_NS):
        for tr in tbl.findall("./w:tr", _W_NS):
            line = []
            for tc in tr.findall("./w:tc", _W_NS):
                texts = [node.text or "" for node in tc.findall(".//w:t", _W_NS)]
                line.append("".join(texts))
            if any(clean_cell(cell) for cell in line):
                table.append(line)
    if table:
        rows, headers = rows_from_table_ex(table, custom_rules)
        if rows:
            return rows, headers
    paragraphs = []
    for para in root.findall(".//w:p", _W_NS):
        texts = [node.text or "" for node in para.findall(".//w:t", _W_NS)]
        line = clean_cell("".join(texts))
        if line:
            paragraphs.append(line)
    return rows_from_text("\n".join(paragraphs)), []


def parse_pdf(data, custom_rules=None):
    return rows_from_text(pdf_plain_text(data)), []


def pdf_plain_text(data):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    pages = []
    for page in reader.pages:
        pages.append(page.extract_text() or "")
    return "\n".join(pages)


def docx_plain_text(data):
    archive = zipfile.ZipFile(io.BytesIO(data))
    root = ET.fromstring(archive.read("word/document.xml"))
    lines = []
    for para in root.findall(".//w:p", _W_NS):
        texts = [node.text or "" for node in para.findall(".//w:t", _W_NS)]
        line = clean_cell("".join(texts))
        if line:
            lines.append(line)
    return "\n".join(lines)


def extract_file_text(filename, data):
    name = str(filename or "").strip().lower()
    if name.endswith(".docx"):
        return docx_plain_text(data)
    if name.endswith(".pdf"):
        return pdf_plain_text(data)
    return ""


def _labeled_line(line):
    return bool(re.search(
        r"(?:公司名|公司|机构|客户|company|官网|网站|website|url|地区|国家|region|country|"
        r"决策人|联系人|decision maker|contact|邮箱|email|电话|phone|linkedin)\s*[:：]",
        str(line or ""), re.I))


def rows_from_text(text):
    """没有表格时，按空行或逐行抽出能认出的客户信息。决策人只保留原文里写明的。"""
    raw = str(text or "")
    blocks = re.split(r"\n\s*\n", raw)
    if len(blocks) == 1:
        lines = [line for line in raw.splitlines() if clean_cell(line)]
        grouped = []
        current = []
        for line in lines:
            if _labeled_line(line):
                current.append(line)
                continue
            if current:
                grouped.append("\n".join(current))
                current = []
            grouped.append(line)
        if current:
            grouped.append("\n".join(current))
        blocks = grouped
    rows = []
    for block in blocks:
        item = extract_row_from_text(block)
        if row_has_customer(item):
            rows.append(item)
        if len(rows) >= MAX_IMPORT_ROWS:
            break
    return rows


def extract_row_from_text(text):
    raw = str(text or "")
    item = empty_row()
    email = _EMAIL_RE.search(raw)
    if email:
        item["email"] = email.group(0)
    linkedin = _LINKEDIN_RE.search(raw)
    if linkedin:
        item["linkedin"] = linkedin.group(0)
    url = _URL_RE.search(raw)
    if url:
        item["website"] = normalize_website(url.group(0).rstrip(").,;"))
    phone = _PHONE_RE.search(raw)
    if phone:
        item["phone"] = clean_cell(phone.group(0))
    labeled = {
        "company": r"(?:公司名|公司|机构|客户|company)\s*[:：]\s*(.+)",
        "region": r"(?:地区|国家|region|country)\s*[:：]\s*(.+)",
        "decision_maker": r"(?:决策人|联系人|decision maker|contact)\s*[:：]\s*(.+)",
        "website": r"(?:官网|网站|website|url)\s*[:：]\s*(.+)",
    }
    for key, pattern in labeled.items():
        match = re.search(pattern, raw, re.I)
        if match:
            item[key] = match.group(1).splitlines()[0]
    if not item["company"]:
        for line in raw.splitlines():
            line = clean_cell(line)
            if not line:
                continue
            if _EMAIL_RE.search(line) or _URL_RE.search(line) or _LINKEDIN_RE.search(line):
                continue
            if header_key(line):
                continue
            item["company"] = line[:120]
            break
    return normalize_row(item)


def parse_import_file(filename, data):
    rows, _headers = parse_import_file_ex(filename, data)
    return rows


def parse_import_file_ex(filename, data, custom_rules=None):
    """解析上传文件，返回 (rows, headers)。custom_rules 来自飞书「导入表头规则」。"""
    name = str(filename or "").strip().lower()
    blob = data or b""
    if not blob:
        raise ValueError("文件是空的")
    if len(blob) > MAX_IMPORT_BYTES:
        raise ValueError("文件超过 8MB")
    if name.endswith(".xlsx"):
        return parse_xlsx(blob, custom_rules)
    if name.endswith(".docx"):
        return parse_docx(blob, custom_rules)
    if name.endswith(".pdf"):
        return parse_pdf(blob, custom_rules)
    if name.endswith(".xls"):
        raise ValueError("请把 Excel 另存为 .xlsx 后再导入")
    if name.endswith(".doc"):
        raise ValueError("请把 Word 另存为 .docx 后再导入")
    raise ValueError("先支持 Excel、Word、PDF")


def extract_prompt(text):
    clipped = str(text or "")[:12000]
    return (
        "从下面的客户名单原文抽出公司记录。只使用原文里写明的信息，不要猜测决策人。"
        "返回 JSON 数组，每项包含 company, website, region, email, phone, linkedin, decision_maker。"
        "没有的字段用空字符串。不要输出 JSON 以外的文字。\n\n" + clipped
    )


def rows_from_llm_json(text):
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?", "", raw).strip()
        raw = re.sub(r"```$", "", raw).strip()
    start = raw.find("[")
    end = raw.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return []
    rows = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        row = normalize_row(item)
        if row_has_customer(row):
            rows.append(row)
        if len(rows) >= MAX_IMPORT_ROWS:
            break
    return rows


def pick_site_prompt(company, region, candidates):
    lines = []
    for index, item in enumerate(candidates or [], 1):
        lines.append("%s. %s | %s" % (index, item.get("url") or "", (item.get("title") or "")[:80]))
    return (
        "判断哪一个候选官网属于这家公司。公司名：%s。地区：%s。\n"
        "只根据候选页面是否就是这家公司来选。都不像就返回 0。只返回一个数字。\n%s"
        % (company or "", region or "", "\n".join(lines))
    )


def company_tokens(company):
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", str(company or ""), flags=re.U)
    parts = [part for part in text.split() if len(part) >= 2]
    stop = {"the", "and", "ltd", "llc", "inc", "co", "company", "corp", "limited", "gmbh", "sa", "sas"}
    return [part for part in parts if part.casefold() not in stop][:6]


def page_matches_company(company, html, url=""):
    blob = ("%s %s" % (url or "", html or "")).casefold()
    tokens = company_tokens(company)
    if not tokens:
        return False
    hits = sum(1 for token in tokens if token.casefold() in blob)
    need = 1 if len(tokens) == 1 else min(2, len(tokens))
    return hits >= need


def source_is_file_import(value):
    return str(value or "").strip() == IMPORT_SOURCE


def source_is_web_search(value):
    text = str(value or "").strip()
    return bool(text) and text != IMPORT_SOURCE
