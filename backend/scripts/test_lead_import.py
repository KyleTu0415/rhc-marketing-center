# -*- coding: utf-8 -*-
"""文件导入解析。不访问飞书、搜索或官网。"""

import io
import os
import sys
import zipfile
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.lead_import import (  # noqa: E402
    IMPORT_SOURCE,
    page_matches_company,
    parse_import_file,
    rows_from_llm_json,
    source_is_web_search,
)


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def _xlsx_bytes(rows):
    sheet_rows = []
    for ridx, row in enumerate(rows, 1):
        cells = []
        for cidx, value in enumerate(row):
            col = chr(ord("A") + cidx)
            cells.append(
                '<c r="%s%s" t="inlineStr"><is><t>%s</t></is></c>'
                % (col, ridx, escape(str(value)))
            )
        sheet_rows.append('<row r="%s">%s</row>' % (ridx, "".join(cells)))
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>%s</sheetData></worksheet>" % "".join(sheet_rows)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("xl/workbook.xml", "<workbook></workbook>")
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def _docx_bytes(lines):
    paragraphs = "".join(
        "<w:p><w:r><w:t>%s</w:t></w:r></w:p>" % escape(line) for line in lines
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>%s</w:body></w:document>" % paragraphs
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", document)
    return buf.getvalue()


def main():
    xlsx = _xlsx_bytes([
        ["公司名", "官网", "地区", "邮箱", "电话", "LinkedIn", "决策人"],
        ["Anatolia Vet", "https://anatolia.example", "Turkey", "a@anatolia.example", "123", "", "Ayse"],
        ["No Site Co", "", "Spain", "", "", "", ""],
    ])
    rows = parse_import_file("customers.xlsx", xlsx)
    check("xlsx-two-rows", len(rows) == 2)
    check("xlsx-keeps-decision-maker", rows[0]["decision_maker"] == "Ayse")
    check("xlsx-empty-website", rows[1]["website"] == "")
    docx = _docx_bytes(["公司名：Blue Clinic", "官网：https://blue.example", "决策人：Omar"])
    word_rows = parse_import_file("list.docx", docx)
    check("docx-company", word_rows and word_rows[0]["company"] == "Blue Clinic")
    check("docx-decision-maker-kept", word_rows[0]["decision_maker"] == "Omar")
    llm_rows = rows_from_llm_json(
        '[{"company":"Gamma","website":"","region":"Mexico","email":"","phone":"","linkedin":"","decision_maker":"Luis"}]'
    )
    check("llm-json-row", llm_rows[0]["company"] == "Gamma" and llm_rows[0]["decision_maker"] == "Luis")
    check("page-match", page_matches_company("Anatolia Vet", "Welcome to Anatolia Vet hospital", "https://anatolia.example"))
    check("search-source-not-import", source_is_web_search("DuckDuckGo搜索") and not source_is_web_search(IMPORT_SOURCE))
    sales = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                     "frontend", "sales.html"),
        encoding="utf-8").read()
    backend_sales = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "frontend", "sales.html"),
        encoding="utf-8").read()
    check("sales-html-synced", sales == backend_sales)
    check("import-button", "批量导入" in sales)
    check("source-filter", "信号来源" in sales and "文件导入" in sales and "全网搜索" in sales)
    check("pool-time-filter-removed", "今日新入池" not in sales and "seg('入池时间'" not in sales)
    check("week-history-kept", "本周新增" in sales and "历史信号" in sales)
    check("signal-assign-header", "信号分配" in sales)
    check("assign-button-removed", "分配认领人" not in sales)
    print("ALL PASS")


if __name__ == "__main__":
    main()
