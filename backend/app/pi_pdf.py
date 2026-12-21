"""按客户 PI 模板把确认后的内容画成 PDF。支持英文和中文，不用 Helvetica 纯文字稿。"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PAGE_W = 1240
PAGE_H = 1754
MARGIN = 48
CONTENT_W = PAGE_W - MARGIN * 2
GRAY = (217, 217, 217)
BLACK = (0, 0, 0)

COMPANY_LINES = (
    "Beijing Real Healthcare Medical Equipment Co.,Ltd.",
    "Room 401, 4th Floor, Building 2, No. 3 Yard, Hongda South Road,",
    "Beijing Economic-Technological Development Area, Beijing, China",
    "Tel: +86 178 4368 3760",
    "Email: Juriane@rhcmed.com",
)
PAYMENT_ROWS = (
    ("Beneficiary's Bank:", "CHINA CITIC BANK"),
    ("Beneficiary's Bank Address:", "China CITIC Bank H.0.General Banking,Beijing, China"),
    ("SWIFT CODE:", "CIBKCNBJ100"),
    ("Beneficiary's Account No. (USD):", "A/C No.: 8110701014202067410"),
    ("Beneficiary's Name.:", "Beijing Real Healthcare Medical Equipment Co.,Ltd"),
    ("Beneficiary's Address:", "Room 401, 4th Floor, Building 2, No. 3 Yard, Hongda South Road, Beijing Economic-Technological Development Area, Beijing, China"),
)


def _asset_path(name: str) -> Path:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "assets" / name,
        here.parent / "frontend" / "assets" / name,
        here.parent.parent / "frontend" / "assets" / name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def _font_path() -> str:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "assets" / "NotoSansSC-Regular.otf",
        here / "assets" / "NotoSansSC-Regular.ttf",
        Path("/Library/Fonts/Arial Unicode.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        Path("/usr/share/fonts/truetype/arphic/uming.ttc"),
    ]
    assets = here / "assets"
    if assets.is_dir():
        for path in sorted(assets.glob("*")):
            if path.suffix.lower() in {".otf", ".ttf", ".ttc"}:
                candidates.insert(0, path)
    for path in candidates:
        if path.is_file():
            return str(path)
    raise FileNotFoundError("找不到可显示中文的字体，无法生成 PI PDF")


def _bold_font_path() -> str:
    candidates = [
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        Path("/Library/Fonts/Arial Bold.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return _font_path()


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    path = _bold_font_path() if bold else _font_path()
    try:
        return ImageFont.truetype(path, size=size)
    except OSError:
        return ImageFont.truetype(path, size=size, index=0)


def _text_size(font: ImageFont.ImageFont, text: str) -> tuple[int, int]:
    box = font.getbbox(text or " ")
    return box[2] - box[0], box[3] - box[1]


def _wrap_text(text: str, font: ImageFont.ImageFont, width: int) -> list[str]:
    raw = str(text or "")
    if not raw:
        return [""]
    lines: list[str] = []
    for paragraph in raw.splitlines() or [""]:
        if not paragraph:
            lines.append("")
            continue
        current = ""
        for char in paragraph:
            trial = current + char
            if _text_size(font, trial)[0] <= width or not current:
                current = trial
            else:
                lines.append(current)
                current = char
        lines.append(current)
    return lines or [""]


def _fit_text(text: str, width: int, height: int, base_size: int) -> tuple[ImageFont.ImageFont, list[str], int]:
    size = max(8, int(base_size or 12))
    while size >= 8:
        font = _load_font(size)
        lines = _wrap_text(text, font, max(8, width))
        line_h = max(size + 4, _text_size(font, "Ag")[1] + 4)
        need = line_h * max(1, len(lines))
        if need <= height or size == 8:
            return font, lines, line_h
        size -= 1
    font = _load_font(8)
    return font, _wrap_text(text, font, max(8, width)), 12


def _draw_box(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], fill: tuple[int, int, int] | None = None) -> None:
    draw.rectangle(box, fill=fill, outline=BLACK, width=1)


def _needed_height(text: str, width: int, height: int, base_size: int, bold: bool = False) -> int:
    pad = 6
    _font, lines, line_h = _fit_text(text, max(8, width - pad * 2), max(8, height - pad * 2), base_size + (1 if bold else 0))
    return pad * 2 + line_h * max(1, len(lines))


def _draw_fitted(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    base_size: int,
    bold: bool = False,
    align: str = "left",
) -> int:
    x0, y0, x1, y1 = box
    pad = 6
    font, lines, line_h = _fit_text(text, x1 - x0 - pad * 2, y1 - y0 - pad * 2, base_size + (1 if bold else 0))
    needed = pad * 2 + line_h * max(1, len(lines))
    text_h = line_h * max(1, len(lines))
    y = y0 + max(pad, (y1 - y0 - text_h) // 2)
    max_y = y1 - pad
    for line in lines:
        if y + line_h > max_y + 1:
            break
        tw, _th = _text_size(font, line)
        if align == "center":
            x = x0 + max(pad, (x1 - x0 - tw) // 2)
        elif align == "right":
            x = max(x0 + pad, x1 - pad - tw)
        else:
            x = x0 + pad
        draw.text((x, y), line, fill=BLACK, font=font)
        y += line_h
    return max(y1 - y0, needed)


def _money_text(value, zero_when_empty: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        return "$0" if zero_when_empty else ""
    if text in {"0", "$0"}:
        return "$0"
    return text


def _pad_lines(lines) -> list[dict]:
    rows = [item if isinstance(item, dict) else {} for item in (lines or [])]
    while len(rows) < 3:
        rows.append({"model": "", "description": "", "qty": "", "unit_price": "", "amount": ""})
    return rows


def _item_cols() -> tuple[int, int, int, int, int]:
    no_w, qty_w, unit_w, amt_w = 40, 84, 128, 96
    return (no_w, CONTENT_W - no_w - qty_w - unit_w - amt_w, qty_w, unit_w, amt_w)


def _payment_rows(data: dict) -> tuple[tuple[str, str], ...]:
    src = data or {}
    values = []
    for (label, default), key in zip(
        PAYMENT_ROWS,
        (
            "beneficiary_bank",
            "beneficiary_bank_address",
            "beneficiary_swift",
            "beneficiary_account",
            "beneficiary_name",
            "beneficiary_address",
        ),
    ):
        if key in src and src.get(key) is not None:
            values.append((label, str(src.get(key) or "")))
        else:
            values.append((label, default))
    return tuple(values)


class _Pager:
    def __init__(self, font_size: int):
        self.font_size = max(9, min(18, int(font_size or 12)))
        self.pages: list[Image.Image] = []
        self.image = self._new_page()
        self.draw = ImageDraw.Draw(self.image)
        self.y = MARGIN
        self.continue_kind = "plain"

    def _new_page(self) -> Image.Image:
        image = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        self.pages.append(image)
        return image

    def ensure(self, height: int) -> None:
        if self.y + height <= PAGE_H - MARGIN:
            return
        self.image = self._new_page()
        self.draw = ImageDraw.Draw(self.image)
        self.y = MARGIN
        self.draw_continue_header()

    def draw_continue_header(self) -> None:
        font = _load_font(self.font_size)
        self.draw.text((MARGIN, self.y), "Proforma Invoice", fill=BLACK, font=font)
        self.y += self.font_size + 16
        if self.continue_kind == "items":
            self.draw_item_header()
        elif self.continue_kind == "payment":
            self.draw_bar("INFORMATION FOR THE PAYMENT:")

    def draw_bar(self, title: str) -> None:
        row_h = max(32, self.font_size + 16)
        self.ensure(row_h)
        box = (MARGIN, self.y, MARGIN + CONTENT_W, self.y + row_h)
        _draw_box(self.draw, box, GRAY)
        _draw_fitted(self.draw, box, title, self.font_size, bold=True)
        self.y += row_h

    def draw_item_header(self) -> None:
        cols = _item_cols()
        headers = ("#", "Model No. & Description", "Quantity\n(Units)", "Unite Price\n(USD)", "Total Price\n(USD)")
        row_h = 52
        self.ensure(row_h)
        x = MARGIN
        for width, title in zip(cols, headers):
            box = (x, self.y, x + width, self.y + row_h)
            _draw_box(self.draw, box, GRAY)
            _draw_fitted(self.draw, box, title, self.font_size, bold=True, align="center")
            x += width
        self.y += row_h

    def payment_row_height(self, label: str, value: str) -> int:
        row_h = 52 if "Address" in label else 36
        return max(
            row_h,
            _needed_height(label, 340, row_h, self.font_size, bold=True),
            _needed_height(value, CONTENT_W - 340, row_h, self.font_size),
        )

    def payment_block_height(self, rows: tuple[tuple[str, str], ...] | None = None) -> int:
        bar_h = max(32, self.font_size + 16)
        rows_h = sum(self.payment_row_height(label, value) for label, value in (rows or PAYMENT_ROWS))
        return bar_h + rows_h + 168

    def draw_payment_row(self, label: str, value: str) -> None:
        row_h = self.payment_row_height(label, value)
        self.ensure(row_h)
        lab = (MARGIN, self.y, MARGIN + 340, self.y + row_h)
        val = (MARGIN + 340, self.y, MARGIN + CONTENT_W, self.y + row_h)
        _draw_box(self.draw, lab, GRAY)
        _draw_box(self.draw, val)
        _draw_fitted(self.draw, lab, label, self.font_size, bold=True)
        _draw_fitted(self.draw, val, value, self.font_size)
        self.y += row_h


def _open_logo() -> Image.Image | None:
    path = _asset_path("pi-logo.jpeg")
    if not path.is_file():
        return None
    return Image.open(path).convert("RGB")


def _open_signature() -> Image.Image | None:
    path = _asset_path("pi-signature.png")
    if not path.is_file():
        return None
    image = Image.open(path).convert("RGBA")
    bg = Image.new("RGBA", image.size, (255, 255, 255, 255))
    return Image.alpha_composite(bg, image).convert("RGB")


def _paste(page: Image.Image, image: Image.Image | None, box: tuple[int, int, int, int]) -> None:
    if image is None:
        return
    x0, y0, x1, y1 = box
    fitted = image.copy()
    fitted.thumbnail((x1 - x0, y1 - y0))
    page.paste(fitted, (x0, y0))


def _draw_deliver_left(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], fixed: str, note: str, font_size: int) -> None:
    x0, y0, x1, y1 = box
    pad = 6
    font = _load_font(font_size)
    text = str(fixed or "")
    _tw, th = _text_size(font, text or " ")
    y = y0 + max(pad, (y1 - y0 - th) // 2)
    draw.text((x0 + pad, y), text, fill=BLACK, font=font)
    note_text = str(note or "").strip()
    if not note_text:
        return
    gap = 12
    note_x0 = x0 + pad + _text_size(font, text or " ")[0] + gap
    _draw_fitted(draw, (note_x0, y0, x1, y1), note_text, font_size, align="left")


def _draw_party_table(
    pager: _Pager,
    title: str,
    left_text: str,
    fields: tuple[tuple[str, str], ...],
    font_size: int,
    left_note: str = "",
) -> None:
    left_w = 736
    lab_w = 128
    val_w = CONTENT_W - left_w - lab_w
    pager.draw_bar(title)
    row_heights = []
    for label, value in fields:
        row_h = 40
        row_h = max(
            row_h,
            _needed_height(label, lab_w, row_h, font_size, bold=True),
            _needed_height(str(value), val_w, row_h, font_size),
        )
        row_heights.append(row_h)
    note = str(left_note or "").strip()
    if note:
        font = _load_font(font_size)
        fixed_w = _text_size(font, str(left_text or "") or " ")[0]
        note_w = max(40, left_w - 24 - fixed_w - 12)
        left_need = max(
            sum(row_heights),
            _needed_height(left_text, left_w, sum(row_heights), font_size),
            _needed_height(note, note_w, sum(row_heights), font_size),
        )
    else:
        left_need = max(sum(row_heights), _needed_height(left_text, left_w, sum(row_heights), font_size))
    if left_need > sum(row_heights):
        row_heights[-1] += left_need - sum(row_heights)
    block_h = sum(row_heights)
    pager.ensure(block_h)
    top = pager.y
    left_box = (MARGIN, top, MARGIN + left_w, top + block_h)
    _draw_box(pager.draw, left_box)
    if note:
        _draw_deliver_left(pager.draw, left_box, left_text, note, font_size)
    else:
        _draw_fitted(pager.draw, left_box, left_text, font_size)
    y = top
    for (label, value), row_h in zip(fields, row_heights):
        lab = (MARGIN + left_w, y, MARGIN + left_w + lab_w, y + row_h)
        val = (MARGIN + left_w + lab_w, y, MARGIN + CONTENT_W, y + row_h)
        _draw_box(pager.draw, lab, GRAY)
        _draw_box(pager.draw, val)
        _draw_fitted(pager.draw, lab, label, font_size, bold=True)
        _draw_fitted(pager.draw, val, str(value), font_size)
        y += row_h
    pager.y = top + block_h


def render_pi_template_pdf(confirmed: dict) -> bytes:
    data = confirmed or {}
    font_size = int(str(data.get("font_size") or "12").strip() or "12")
    pager = _Pager(font_size)
    logo = _open_logo()
    signature = _open_signature()

    header_h = 150
    pager.ensure(header_h)
    _paste(pager.image, logo, (MARGIN, pager.y, MARGIN + 280, pager.y + 90))
    info_font = _load_font(max(11, font_size))
    name_font = _load_font(max(12, font_size) + 1, bold=True)
    info_y = pager.y
    for index, line in enumerate(COMPANY_LINES):
        font = name_font if index == 0 else info_font
        tw, _th = _text_size(font, line)
        pager.draw.text((PAGE_W - MARGIN - tw, info_y), line, fill=BLACK, font=font)
        info_y += (font_size + 9) if index == 0 else (font_size + 8)
    pager.y += header_h

    title_font = _load_font(max(22, font_size + 10))
    title = "Proforma Invoice"
    tw, th = _text_size(title_font, title)
    title_x = (PAGE_W - tw) / 2
    pager.draw.text((title_x, pager.y), title, fill=BLACK, font=title_font)
    pager.draw.line((title_x, pager.y + th + 4, title_x + tw, pager.y + th + 4), fill=BLACK, width=2)
    pager.y += th + 24

    invoice_left = "\n".join((
        "Company: " + str(data.get("company") or data.get("customer_name") or ""),
        "Address: " + str(data.get("address") or ""),
        "Contact Person: " + str(data.get("contact_person") or ""),
        "Tel: " + str(data.get("tel") or ""),
        "Cell: " + str(data.get("cell") or ""),
    ))
    _draw_party_table(
        pager,
        "INVOICE TO:",
        invoice_left,
        (
            ("PO No:", data.get("po_no") or ""),
            ("Invoice No:", data.get("pi_no") or data.get("invoice_no") or ""),
            ("Invoice Date:", data.get("invoice_date") or ""),
            ("Shipping Term:", data.get("shipping_term") or ""),
            ("Payment Terms:", data.get("payment_terms") or ""),
        ),
        font_size,
    )
    pager.y += 12
    _draw_party_table(
        pager,
        "DELIVER TO:",
        "The Same as INVOICE TO",
        (
            ("Delivery Time:", data.get("delivery_time") or ""),
            ("Ship Via:", data.get("ship_via") or ""),
            ("Departure Port:", data.get("departure_port") or ""),
            ("Destination Port:", data.get("destination_port") or ""),
        ),
        font_size,
        left_note=str(data.get("deliver_note") or ""),
    )
    pager.y += 12

    pager.continue_kind = "items"
    pager.draw_bar("ITEMS:")
    pager.draw_item_header()
    cols = _item_cols()
    lines = _pad_lines(data.get("lines") or [])
    for index, item in enumerate(lines, start=1):
        row = item if isinstance(item, dict) else {}
        values = (
            str(index),
            str(row.get("description") or row.get("model") or ""),
            str(row.get("qty") or ""),
            str(row.get("unit_price") or ""),
            str(row.get("amount") or ""),
        )
        heights = []
        for width, value in zip(cols, values):
            font, wrapped, line_h = _fit_text(value, width - 12, 400, font_size)
            heights.append(12 + line_h * max(1, len(wrapped)))
        row_h = max(40, max(heights))
        pager.ensure(row_h)
        x = MARGIN
        aligns = ("center", "left", "center", "center", "center")
        for width, value, align in zip(cols, values, aligns):
            box = (x, pager.y, x + width, pager.y + row_h)
            _draw_box(pager.draw, box)
            _draw_fitted(pager.draw, box, value, font_size, align=align)
            x += width
        pager.y += row_h

    totals = (
        ("Sub-Total", _money_text(data.get("subtotal"), True)),
        ("Freight Cost", _money_text(data.get("freight_cost"), False)),
        ("Grand Total US$", _money_text(data.get("grand_total") or data.get("amount"), True)),
    )
    blank_w = cols[0] + cols[1] + cols[2]
    for label, value in totals:
        pager.ensure(40)
        blank = (MARGIN, pager.y, MARGIN + blank_w, pager.y + 40)
        lab = (MARGIN + blank_w, pager.y, MARGIN + blank_w + cols[3], pager.y + 40)
        val = (lab[2], pager.y, MARGIN + CONTENT_W, pager.y + 40)
        _draw_box(pager.draw, blank)
        _draw_box(pager.draw, lab, GRAY)
        _draw_box(pager.draw, val)
        _draw_fitted(pager.draw, lab, label, font_size, bold=True)
        _draw_fitted(pager.draw, val, str(value), font_size, align="center")
        pager.y += 40

    pager.continue_kind = "plain"
    words = str(data.get("amount_words") or "ZERO")
    amount_line = "TOTAL AMOUNT: SAY US DOLLARS " + words + " ONLY."
    amount_h = max(36, _needed_height(amount_line, CONTENT_W, 36, font_size, bold=True))
    pager.ensure(amount_h + 8)
    pager.y += 8
    _draw_fitted(pager.draw, (MARGIN, pager.y, MARGIN + CONTENT_W, pager.y + amount_h), amount_line, font_size, bold=True)
    pager.y += amount_h + 12

    pager.continue_kind = "plain"
    payment_rows = _payment_rows(data)
    if pager.y + pager.payment_block_height(payment_rows) > PAGE_H - MARGIN:
        pager.image = pager._new_page()
        pager.draw = ImageDraw.Draw(pager.image)
        pager.y = MARGIN
        pager.draw_continue_header()
    pager.continue_kind = "plain"
    close_top = pager.y
    pager.draw_bar("INFORMATION FOR THE PAYMENT:")
    pager.continue_kind = "payment"
    for label, value in payment_rows:
        page_before = pager.image
        pager.draw_payment_row(label, value)
        if pager.image is not page_before:
            close_top = MARGIN + pager.font_size + 16
    sign_h = 168
    page_before = pager.image
    pager.continue_kind = "plain"
    pager.ensure(sign_h)
    if pager.image is not page_before:
        close_top = pager.y
    sign_top = pager.y
    pager.y += sign_h
    _draw_box(pager.draw, (MARGIN, close_top, MARGIN + CONTENT_W, pager.y))
    stamp_box = (MARGIN + CONTENT_W - 340, sign_top + 16, MARGIN + CONTENT_W - 16, sign_top + 150)
    _paste(pager.image, signature, stamp_box)
    label_font = _load_font(font_size)
    stamp_h = stamp_box[3] - stamp_box[1]
    dash_y = stamp_box[1] + int(stamp_h * 0.75)
    auth_w, _auth_h = _text_size(label_font, "Authorized by:")
    sign_w, _sign_h = _text_size(label_font, "Signature:")
    pager.draw.text((stamp_box[0] - 10 - auth_w, sign_top + 36), "Authorized by:", fill=BLACK, font=label_font)
    pager.draw.text((stamp_box[0] - 10 - sign_w, dash_y - font_size + 2), "Signature:", fill=BLACK, font=label_font)

    pdf = io.BytesIO()
    pages = pager.pages
    pages[0].save(pdf, format="PDF", save_all=True, append_images=pages[1:], resolution=144)
    return pdf.getvalue()
