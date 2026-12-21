"""按客户 PI 模板把确认后的内容画成 PDF。支持英文和中文，不用 Helvetica 纯文字稿。"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PAGE_W = 1240
PAGE_H = 1754
MARGIN = 48
CONTENT_W = PAGE_W - MARGIN * 2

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


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    path = _font_path()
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


def _draw_box(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int]) -> None:
    draw.rectangle(box, outline=(0, 0, 0), width=1)


def _needed_height(text: str, width: int, height: int, base_size: int, bold: bool = False) -> int:
    pad = 6
    _font, lines, line_h = _fit_text(text, max(8, width - pad * 2), max(8, height - pad * 2), base_size + (1 if bold else 0))
    return pad * 2 + line_h * max(1, len(lines))


def _draw_fitted(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, base_size: int, bold: bool = False) -> int:
    x0, y0, x1, y1 = box
    pad = 6
    font, lines, line_h = _fit_text(text, x1 - x0 - pad * 2, y1 - y0 - pad * 2, base_size + (1 if bold else 0))
    needed = pad * 2 + line_h * max(1, len(lines))
    y = y0 + pad
    max_y = y1 - pad
    for line in lines:
        if y + line_h > max_y + 1:
            break
        draw.text((x0 + pad, y), line, fill=(0, 0, 0), font=font)
        y += line_h
    return max(y1 - y0, needed)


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
        self.draw.text((MARGIN, self.y), "Proforma Invoice", fill=(0, 0, 0), font=font)
        self.y += self.font_size + 16
        if self.continue_kind == "items":
            self.draw_item_header()
        elif self.continue_kind == "payment":
            self.draw.text((MARGIN, self.y), "INFORMATION FOR THE PAYMENT:", fill=(0, 0, 0), font=font)
            self.y += self.font_size + 10
        elif self.continue_kind == "closing":
            self.draw_payment_block()

    def draw_item_header(self) -> None:
        cols = _item_cols()
        headers = ("#", "Model No. & Description", "Quantity (Units)", "Unit Price (USD)", "Total Price (USD)")
        row_h = 42
        self.ensure(row_h)
        x = MARGIN
        for width, title in zip(cols, headers):
            box = (x, self.y, x + width, self.y + row_h)
            _draw_box(self.draw, box)
            _draw_fitted(self.draw, box, title, self.font_size, bold=True)
            x += width
        self.y += row_h

    def draw_payment_block(self) -> None:
        font = _load_font(self.font_size)
        self.draw.text((MARGIN, self.y), "INFORMATION FOR THE PAYMENT:", fill=(0, 0, 0), font=font)
        self.y += self.font_size + 10
        for label, value in PAYMENT_ROWS:
            row_h = 52 if "Address" in label else 36
            row_h = max(
                row_h,
                _needed_height(label, 340, row_h, self.font_size, bold=True),
                _needed_height(value, CONTENT_W - 340, row_h, self.font_size),
            )
            lab = (MARGIN, self.y, MARGIN + 340, self.y + row_h)
            val = (MARGIN + 340, self.y, MARGIN + CONTENT_W, self.y + row_h)
            _draw_box(self.draw, lab)
            _draw_box(self.draw, val)
            _draw_fitted(self.draw, lab, label, self.font_size, bold=True)
            _draw_fitted(self.draw, val, value, self.font_size)
            self.y += row_h


def _item_cols() -> tuple[int, int, int, int, int]:
    return (70, 520, 200, 210, CONTENT_W - 1000)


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
    info_x = MARGIN + 300
    info_y = pager.y
    for line in COMPANY_LINES:
        pager.draw.text((info_x, info_y), line, fill=(0, 0, 0), font=info_font)
        info_y += font_size + 8
    pager.y += header_h

    title_font = _load_font(max(22, font_size + 10))
    title = "Proforma Invoice"
    tw, th = _text_size(title_font, title)
    pager.draw.text(((PAGE_W - tw) / 2, pager.y), title, fill=(0, 0, 0), font=title_font)
    pager.y += th + 24

    left_w = 620
    right_x = MARGIN + left_w + 16
    right_w = CONTENT_W - left_w - 16
    block_top = pager.y
    label_font = _load_font(font_size)
    pager.draw.text((MARGIN, pager.y), "INVOICE TO:", fill=(0, 0, 0), font=label_font)
    pager.y += font_size + 10
    invoice_fields = (
        ("Company", data.get("company") or data.get("customer_name") or ""),
        ("Address", data.get("address") or ""),
        ("Contact Person", data.get("contact_person") or ""),
        ("Tel", data.get("tel") or ""),
        ("Cell", data.get("cell") or ""),
    )
    left_y = pager.y
    for label, value in invoice_fields:
        text = f"{label}: {value}".rstrip()
        box_h = 36 if label != "Address" else 64
        box_h = max(box_h, _needed_height(text, left_w, box_h, font_size))
        box = (MARGIN, left_y, MARGIN + left_w, left_y + box_h)
        _draw_box(pager.draw, box)
        _draw_fitted(pager.draw, box, text, font_size)
        left_y += box_h

    right_fields = (
        ("PO No", data.get("po_no") or ""),
        ("Invoice No", data.get("pi_no") or data.get("invoice_no") or ""),
        ("Invoice Date", data.get("invoice_date") or ""),
        ("Shipping Term", data.get("shipping_term") or ""),
        ("Payment Terms", data.get("payment_terms") or ""),
    )
    right_y = block_top
    for label, value in right_fields:
        box_h = 48
        box_h = max(
            box_h,
            _needed_height(label, 150, box_h, font_size, bold=True),
            _needed_height(str(value), right_w - 150, box_h, font_size),
        )
        lab = (right_x, right_y, right_x + 150, right_y + box_h)
        val = (right_x + 150, right_y, right_x + right_w, right_y + box_h)
        _draw_box(pager.draw, lab)
        _draw_box(pager.draw, val)
        _draw_fitted(pager.draw, lab, label, font_size, bold=True)
        _draw_fitted(pager.draw, val, str(value), font_size)
        right_y += box_h
    pager.y = max(left_y, right_y) + 18

    pager.ensure(160)
    pager.draw.text((MARGIN, pager.y), "DELIVER TO:", fill=(0, 0, 0), font=label_font)
    deliver_top = pager.y + font_size + 10
    deliver_h = max(120, _needed_height(str(data.get("deliver_to") or ""), left_w, 120, font_size))
    deliver_box = (MARGIN, deliver_top, MARGIN + left_w, deliver_top + deliver_h)
    _draw_box(pager.draw, deliver_box)
    _draw_fitted(pager.draw, deliver_box, str(data.get("deliver_to") or ""), font_size)
    ship_fields = (
        ("Delivery Time", data.get("delivery_time") or ""),
        ("Ship Via", data.get("ship_via") or ""),
        ("Departure Port", data.get("departure_port") or ""),
        ("Destination Port", data.get("destination_port") or ""),
    )
    ship_y = pager.y
    for label, value in ship_fields:
        box_h = 42
        box_h = max(
            box_h,
            _needed_height(label, 160, box_h, font_size, bold=True),
            _needed_height(str(value), right_w - 160, box_h, font_size),
        )
        lab = (right_x, ship_y, right_x + 160, ship_y + box_h)
        val = (right_x + 160, ship_y, right_x + right_w, ship_y + box_h)
        _draw_box(pager.draw, lab)
        _draw_box(pager.draw, val)
        _draw_fitted(pager.draw, lab, label, font_size, bold=True)
        _draw_fitted(pager.draw, val, str(value), font_size)
        ship_y += box_h
    pager.y = max(deliver_box[3], ship_y) + 18

    pager.continue_kind = "items"
    pager.ensure(70)
    pager.draw.text((MARGIN, pager.y), "ITEMS:", fill=(0, 0, 0), font=label_font)
    pager.y += font_size + 10
    pager.draw_item_header()
    cols = _item_cols()
    lines = data.get("lines") or [{}]
    if not lines:
        lines = [{}]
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
        for width, value in zip(cols, values):
            box = (x, pager.y, x + width, pager.y + row_h)
            _draw_box(pager.draw, box)
            _draw_fitted(pager.draw, box, value, font_size)
            x += width
        pager.y += row_h

    pager.continue_kind = "plain"
    totals = (
        ("Sub-Total", data.get("subtotal") or ""),
        ("Freight Cost", data.get("freight_cost") or ""),
        ("Grand Total US$", data.get("grand_total") or data.get("amount") or ""),
    )
    for label, value in totals:
        pager.ensure(40)
        lab = (MARGIN + cols[0] + cols[1] + cols[2], pager.y, MARGIN + cols[0] + cols[1] + cols[2] + cols[3], pager.y + 40)
        val = (lab[2], pager.y, MARGIN + CONTENT_W, pager.y + 40)
        _draw_box(pager.draw, lab)
        _draw_box(pager.draw, val)
        _draw_fitted(pager.draw, lab, label, font_size, bold=True)
        _draw_fitted(pager.draw, val, str(value), font_size)
        pager.y += 40

    words = str(data.get("amount_words") or "")
    amount_line = "TOTAL AMOUNT: SAY US DOLLARS " + (words or "") + " ONLY."
    amount_h = max(56, _needed_height(amount_line, CONTENT_W, 56, font_size, bold=True))
    pager.ensure(amount_h)
    box = (MARGIN, pager.y, MARGIN + CONTENT_W, pager.y + amount_h)
    _draw_box(pager.draw, box)
    _draw_fitted(pager.draw, box, amount_line, font_size, bold=True)
    pager.y = box[3] + 16

    pager.continue_kind = "payment"
    pager.ensure(40)
    pager.draw.text((MARGIN, pager.y), "INFORMATION FOR THE PAYMENT:", fill=(0, 0, 0), font=label_font)
    pager.y += font_size + 10
    for label, value in PAYMENT_ROWS:
        row_h = 52 if "Address" in label else 36
        row_h = max(
            row_h,
            _needed_height(label, 340, row_h, font_size, bold=True),
            _needed_height(value, CONTENT_W - 340, row_h, font_size),
        )
        pager.ensure(row_h)
        lab = (MARGIN, pager.y, MARGIN + 340, pager.y + row_h)
        val = (MARGIN + 340, pager.y, MARGIN + CONTENT_W, pager.y + row_h)
        _draw_box(pager.draw, lab)
        _draw_box(pager.draw, val)
        _draw_fitted(pager.draw, lab, label, font_size, bold=True)
        _draw_fitted(pager.draw, val, value, font_size)
        pager.y += row_h

    sign_h = 180
    if pager.y + sign_h > PAGE_H - MARGIN:
        pager.continue_kind = "closing"
        pager.image = pager._new_page()
        pager.draw = ImageDraw.Draw(pager.image)
        pager.y = MARGIN
        pager.draw_continue_header()
    pager.y += 24
    sign_x = MARGIN + CONTENT_W - 420
    pager.draw.text((sign_x, pager.y), "Authorized by:", fill=(0, 0, 0), font=label_font)
    pager.y += font_size + 12
    pager.draw.text((sign_x, pager.y), "Signature:", fill=(0, 0, 0), font=label_font)
    _paste(pager.image, signature, (sign_x + 110, pager.y - 10, sign_x + 400, pager.y + 110))

    pdf = io.BytesIO()
    pages = pager.pages
    pages[0].save(pdf, format="PDF", save_all=True, append_images=pages[1:], resolution=144)
    return pdf.getvalue()
