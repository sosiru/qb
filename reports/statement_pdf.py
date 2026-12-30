"""Branded, M-PESA-style statement PDF renderer (ReportLab).

The renderer only lays out what it is given; the figures come from the statement builders
(reports.statements). Layout, top to bottom:

  header band (every page)   logo left, statement title + period right, thin brand rule
  customer block             two columns of label / value pairs
  figure boxes               opening balance, money in, money out, closing balance
  summary                    one row per transaction type with Paid in / Paid out and a totals row
  verification               QR + signed verify link (only when a verify URL is supplied)
  detailed statement         Receipt No | Completion Time | Details | Status | Paid In | Withdrawn | Balance,
                             navy header repeated on every page, zebra rows, right-aligned amounts
  footer (every page)        statement reference, disclaimer, support contacts, "Page X of Y"

Text is set in Inter (bundled under static/assets/fonts, SIL OFL 1.1) so characters such as the em dash
render instead of printing "?". Long text sits in Paragraphs, which wrap on word boundaries.
"""
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import BaseDocTemplate, Frame, KeepTogether, PageTemplate, Paragraph, Spacer, Table, TableStyle

ASSETS = Path(__file__).resolve().parent / "static" / "assets"
FONT_DIR = ASSETS / "fonts"
FONT = "Inter"
FONT_SEMIBOLD = "Inter-SemiBold"
FONT_BOLD = "Inter-Bold"

PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN_X = 15 * mm
HEADER_HEIGHT = 30 * mm
FOOTER_HEIGHT = 18 * mm

INK = colors.HexColor("#0f1b33")
MUTED = colors.HexColor("#5b6b85")
GRID = colors.HexColor("#d9e2f1")
WHITE = colors.white


@dataclass
class Brand:
    """Statement palette. Defaults are QuickBills; RentWave passes its own."""

    navy: str = "#011a67"
    blue: str = "#116cf4"
    accent: str = "#fb7601"
    sky: str = "#f3f7fe"
    sky_line: str = "#dbe7fd"


@dataclass
class Column:
    header: str
    width: float  # share of the usable width; the shares are normalised
    align: str = "LEFT"


@dataclass
class StatementDocument:
    title: str
    product: str
    brand: Brand
    logo_path: object = None
    customer: list = field(default_factory=list)  # [(label, value)]
    figures: list = field(default_factory=list)  # [(label, value, emphasis)]
    summary_title: str = "Summary"
    summary_headers: tuple = ("Transaction type", "Paid in", "Paid out")
    summary_rows: list = field(default_factory=list)  # [(label, value, value)]
    summary_total: tuple = None
    detail_title: str = "Detailed statement"
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)  # list of cell lists; str values are wrapped in Paragraphs
    muted_rows: set = field(default_factory=set)  # indexes of rows with no balance effect (failed, pending)
    empty_message: str = "No transactions in this period."
    notes: list = field(default_factory=list)
    reference: str = ""
    period_label: str = ""
    disclaimer: str = ""
    support_line: str = ""
    powered_by_mark: object = None  # path to the product mark; shows "Powered by <product>" in the footer
    verify_url: str = ""
    verify_text: str = ""
    author: str = ""
    subject: str = ""
    keywords: str = ""


_fonts_registered = False


def register_fonts():
    global _fonts_registered
    if _fonts_registered:
        return
    pdfmetrics.registerFont(TTFont(FONT, str(FONT_DIR / "Inter-Regular.ttf")))
    pdfmetrics.registerFont(TTFont(FONT_SEMIBOLD, str(FONT_DIR / "Inter-SemiBold.ttf")))
    pdfmetrics.registerFont(TTFont(FONT_BOLD, str(FONT_DIR / "Inter-Bold.ttf")))
    pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=FONT_BOLD, italic=FONT, boldItalic=FONT_BOLD)
    _fonts_registered = True


def readable_image(path):
    """An ImageReader for `path`, or None when it is missing or not a readable image."""
    if not path:
        return None
    try:
        reader = ImageReader(str(path))
        width, height = reader.getSize()
        return reader if width and height else None
    except Exception:  # noqa: BLE001 - any unreadable or corrupt logo falls back to the product logo
        return None


def _styles(brand):
    navy = colors.HexColor(brand.navy)
    return {
        "label": ParagraphStyle("label", fontName=FONT, fontSize=7.4, leading=9.5, textColor=MUTED),
        "value": ParagraphStyle("value", fontName=FONT_SEMIBOLD, fontSize=8.2, leading=10.4, textColor=INK),
        "section": ParagraphStyle("section", fontName=FONT_BOLD, fontSize=8.6, leading=11, textColor=navy, spaceBefore=2),
        "cell": ParagraphStyle("cell", fontName=FONT, fontSize=7.3, leading=9.1, textColor=INK),
        "cell_muted": ParagraphStyle("cell_muted", fontName=FONT, fontSize=7.3, leading=9.1, textColor=MUTED),
        "cell_right": ParagraphStyle("cell_right", fontName=FONT, fontSize=7.3, leading=9.1, textColor=INK, alignment=TA_RIGHT),
        "head": ParagraphStyle("head", fontName=FONT_SEMIBOLD, fontSize=7.2, leading=9, textColor=WHITE),
        "head_right": ParagraphStyle("head_right", fontName=FONT_SEMIBOLD, fontSize=7.2, leading=9, textColor=WHITE, alignment=TA_RIGHT),
        "fig_label": ParagraphStyle("fig_label", fontName=FONT, fontSize=7.2, leading=9, textColor=MUTED),
        "fig_value": ParagraphStyle("fig_value", fontName=FONT_BOLD, fontSize=11.5, leading=14, textColor=navy),
        "fig_label_em": ParagraphStyle("fig_label_em", fontName=FONT, fontSize=7.2, leading=9, textColor=colors.HexColor("#c9d6f5")),
        "fig_value_em": ParagraphStyle("fig_value_em", fontName=FONT_BOLD, fontSize=11.5, leading=14, textColor=WHITE),
        "note": ParagraphStyle("note", fontName=FONT, fontSize=7, leading=9.2, textColor=MUTED),
        "verify": ParagraphStyle("verify", fontName=FONT, fontSize=7.2, leading=9.6, textColor=INK, alignment=TA_LEFT),
    }


def _p(text, style):
    return Paragraph(escape(str(text if text is not None else "")).replace("\n", "<br/>"), style)


class _NumberedCanvas(rl_canvas.Canvas):
    """Defers page output so every page can print "Page X of Y"."""

    def __init__(self, *args, statement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._statement = statement
        self._saved_pages = []

    def showPage(self):
        self._saved_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved_pages)
        for state in self._saved_pages:
            self.__dict__.update(state)
            self._statement.draw_chrome(self, self._pageNumber, total)
            super().showPage()
        super().save()


class StatementRenderer:
    def __init__(self, document: StatementDocument):
        register_fonts()
        self.doc = document
        self.brand = document.brand
        self.navy = colors.HexColor(self.brand.navy)
        self.blue = colors.HexColor(self.brand.blue)
        self.accent = colors.HexColor(self.brand.accent)
        self.sky = colors.HexColor(self.brand.sky)
        self.sky_line = colors.HexColor(self.brand.sky_line)
        self.styles = _styles(self.brand)
        self.logo = readable_image(document.logo_path)
        self.mark = readable_image(document.powered_by_mark)
        self.usable_width = PAGE_WIDTH - 2 * MARGIN_X

    # ------------------------------------------------------------------ page chrome

    def draw_chrome(self, c, page_number, page_count):
        c.saveState()
        self._draw_header(c)
        self._draw_footer(c, page_number, page_count)
        c.restoreState()

    def _draw_header(self, c):
        top = PAGE_HEIGHT - 12 * mm
        logo_height = 11 * mm
        if self.logo:
            width, height = self.logo.getSize()
            draw_width = min(logo_height * width / height, 62 * mm)
            draw_height = draw_width * height / width
            c.drawImage(self.logo, MARGIN_X, top - draw_height + 1 * mm, width=draw_width, height=draw_height, mask="auto")
        else:
            c.setFont(FONT_BOLD, 16)
            c.setFillColor(self.navy)
            c.drawString(MARGIN_X, top - 7 * mm, self.doc.product)
        right = PAGE_WIDTH - MARGIN_X
        c.setFillColor(self.navy)
        c.setFont(FONT_BOLD, 14)
        c.drawRightString(right, top - 4.5 * mm, self.doc.title)
        if self.doc.period_label:
            c.setFont(FONT, 8)
            c.setFillColor(MUTED)
            c.drawRightString(right, top - 9.2 * mm, self.doc.period_label)
        rule_y = PAGE_HEIGHT - HEADER_HEIGHT + 3 * mm
        c.setStrokeColor(self.blue)
        c.setLineWidth(1.1)
        c.line(MARGIN_X, rule_y, right, rule_y)
        c.setStrokeColor(self.accent)
        c.setLineWidth(1.1)
        c.line(MARGIN_X, rule_y, MARGIN_X + 18 * mm, rule_y)

    def _draw_footer(self, c, page_number, page_count):
        right = PAGE_WIDTH - MARGIN_X
        base = 9 * mm
        c.setStrokeColor(GRID)
        c.setLineWidth(0.6)
        c.line(MARGIN_X, base + 8.5 * mm, right, base + 8.5 * mm)
        c.setFont(FONT_SEMIBOLD, 7)
        c.setFillColor(self.navy)
        reference = f"Statement ref {self.doc.reference}" if self.doc.reference else self.doc.title
        c.drawString(MARGIN_X, base + 5 * mm, reference)
        c.setFont(FONT, 6.6)
        c.setFillColor(MUTED)
        if self.doc.disclaimer:
            c.drawString(MARGIN_X, base + 1.8 * mm, self._fit(self.doc.disclaimer, FONT, 6.6, self.usable_width * 0.78))
        if self.doc.support_line:
            c.drawString(MARGIN_X, base - 1.4 * mm, self._fit(self.doc.support_line, FONT, 6.6, self.usable_width * 0.78))
        c.setFont(FONT_SEMIBOLD, 7)
        c.setFillColor(INK)
        c.drawRightString(right, base + 5 * mm, f"Page {page_number} of {page_count}")
        if self.mark:
            width, height = self.mark.getSize()
            mark_height = 4.2 * mm
            mark_width = mark_height * width / height
            c.drawImage(self.mark, right - mark_width, base - 2.2 * mm, width=mark_width, height=mark_height, mask="auto")
            c.setFont(FONT, 6.6)
            c.setFillColor(MUTED)
            c.drawRightString(right - mark_width - 1.2 * mm, base - 0.6 * mm, f"Powered by {self.doc.product}")

    @staticmethod
    def _fit(text, font, size, width):
        if pdfmetrics.stringWidth(text, font, size) <= width:
            return text
        while text and pdfmetrics.stringWidth(text + "…", font, size) > width:
            text = text[:-1]
        return text.rstrip() + "…"

    # ------------------------------------------------------------------ story

    def _section(self, title):
        return _p(title.upper(), self.styles["section"])

    def _customer_block(self):
        pairs = list(self.doc.customer)
        half = (len(pairs) + 1) // 2
        left, right = pairs[:half], pairs[half:]
        rows = []
        for index in range(half):
            row = []
            for side in (left, right):
                if index < len(side):
                    label, value = side[index]
                    row += [_p(label, self.styles["label"]), _p(value or "-", self.styles["value"])]
                else:
                    row += ["", ""]
            rows.append(row)
        width = self.usable_width
        table = Table(rows, colWidths=[width * 0.16, width * 0.34, width * 0.16, width * 0.34])
        table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 2.2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
        ]))
        return table

    def _figures(self):
        if not self.doc.figures:
            return None
        cells, styles = [], []
        count = len(self.doc.figures)
        gap = 2.5 * mm
        box_width = (self.usable_width - gap * (count - 1)) / count
        for index, (label, value, emphasis) in enumerate(self.doc.figures):
            label_style = self.styles["fig_label_em" if emphasis else "fig_label"]
            value_style = self.styles["fig_value_em" if emphasis else "fig_value"]
            box = Table([[_p(label, label_style)], [_p(value, value_style)]], colWidths=[box_width])
            box.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), self.navy if emphasis else self.sky),
                ("BOX", (0, 0), (-1, -1), 0.6, self.navy if emphasis else self.sky_line),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (0, 0), 6),
                ("BOTTOMPADDING", (0, -1), (-1, -1), 7),
                ("TOPPADDING", (0, 1), (-1, 1), 1),
            ]))
            cells.append(box)
            if index < count - 1:
                cells.append("")
        widths = []
        for index in range(count):
            widths.append(box_width)
            if index < count - 1:
                widths.append(gap)
        table = Table([cells], colWidths=widths)
        table.setStyle(TableStyle(styles + [
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        return table

    def _summary(self):
        s = self.styles
        headers = self.doc.summary_headers
        data = [[_p(headers[0], s["head"])] + [_p(h, s["head_right"]) for h in headers[1:]]]
        for row in self.doc.summary_rows:
            data.append([_p(row[0], s["cell"])] + [_p(v, s["cell_right"]) for v in row[1:]])
        if self.doc.summary_total:
            bold = ParagraphStyle("total", parent=s["cell"], fontName=FONT_BOLD)
            bold_right = ParagraphStyle("total_right", parent=s["cell_right"], fontName=FONT_BOLD)
            total = self.doc.summary_total
            data.append([_p(total[0], bold)] + [_p(v, bold_right) for v in total[1:]])
        extra = len(headers) - 1
        first = 0.52 if extra == 2 else max(0.3, 1 - 0.18 * extra)
        rest = (1 - first) / extra
        table = Table(data, colWidths=[self.usable_width * first] + [self.usable_width * rest] * extra, repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), self.navy),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LINEBELOW", (0, 1), (-1, -1), 0.4, GRID),
            ("BOX", (0, 0), (-1, -1), 0.5, GRID),
            ("TOPPADDING", (0, 0), (-1, -1), 3.6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.6),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]
        if self.doc.summary_total:
            style += [("BACKGROUND", (0, -1), (-1, -1), self.sky), ("LINEABOVE", (0, -1), (-1, -1), 0.8, self.navy)]
        table.setStyle(TableStyle(style))
        return table

    def _verification(self):
        if not self.doc.verify_url:
            return None
        size = 21 * mm
        widget = QrCodeWidget(self.doc.verify_url, barLevel="M")
        x1, y1, x2, y2 = widget.getBounds()
        drawing = Drawing(size, size, transform=[size / (x2 - x1), 0, 0, size / (y2 - y1), 0, 0])
        widget.barFillColor = self.navy
        drawing.add(widget)
        text = Paragraph(self.doc.verify_text, self.styles["verify"])
        table = Table([[drawing, text]], colWidths=[size + 4 * mm, self.usable_width - size - 4 * mm])
        table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("BOX", (0, 0), (-1, -1), 0.5, self.sky_line),
            ("BACKGROUND", (0, 0), (-1, -1), WHITE),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        return table

    def _detail(self):
        s = self.styles
        columns = self.doc.columns
        total_share = sum(col.width for col in columns) or 1
        widths = [self.usable_width * col.width / total_share for col in columns]
        data = [[_p(col.header, s["head_right"] if col.align == "RIGHT" else s["head"]) for col in columns]]
        for index, row in enumerate(self.doc.rows):
            muted = index in self.doc.muted_rows
            cells = []
            for col, value in zip(columns, row):
                if isinstance(value, str) or value is None:
                    if col.align == "RIGHT":
                        style = s["cell_right"]
                    else:
                        style = s["cell_muted"] if muted else s["cell"]
                    cells.append(_p(value or "", style))
                else:
                    cells.append(value)
            data.append(cells)
        if not self.doc.rows:
            data.append([_p(self.doc.empty_message, s["cell_muted"])] + [""] * (len(columns) - 1))
        table = Table(data, colWidths=widths, repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), self.navy),
            ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
            ("VALIGN", (0, 1), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, self.sky]),
            ("LINEBELOW", (0, 1), (-1, -1), 0.35, GRID),
            ("LINEAFTER", (0, 1), (-2, -1), 0.35, GRID),
            ("BOX", (0, 0), (-1, -1), 0.5, GRID),
            ("TOPPADDING", (0, 0), (-1, -1), 3.2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.4),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]
        if not self.doc.rows:
            style.append(("SPAN", (0, 1), (-1, 1)))
        table.setStyle(TableStyle(style))
        return table

    def render(self):
        buffer = BytesIO()
        template = BaseDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=MARGIN_X,
            rightMargin=MARGIN_X,
            topMargin=HEADER_HEIGHT,
            bottomMargin=FOOTER_HEIGHT + 4 * mm,
            title=self.doc.title,
            author=self.doc.author or self.doc.product,
            subject=self.doc.subject,
            keywords=self.doc.keywords,
            creator=self.doc.product,
            producer=self.doc.product,
            initialFontName=FONT,
            initialFontSize=8,
        )
        frame = Frame(MARGIN_X, template.bottomMargin, self.usable_width, PAGE_HEIGHT - template.topMargin - template.bottomMargin,
                      leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0, id="body")
        template.addPageTemplates([PageTemplate(id="statement", frames=[frame])])
        story = [self._customer_block(), Spacer(1, 4.5 * mm)]
        figures = self._figures()
        if figures:
            story += [figures, Spacer(1, 5 * mm)]
        if self.doc.summary_rows or self.doc.summary_total:
            story += [KeepTogether([self._section(self.doc.summary_title), Spacer(1, 1.6 * mm), self._summary()]), Spacer(1, 4.5 * mm)]
        verification = self._verification()
        if verification:
            story += [verification, Spacer(1, 4.5 * mm)]
        story += [self._section(self.doc.detail_title), Spacer(1, 1.6 * mm), self._detail()]
        for note in self.doc.notes:
            story += [Spacer(1, 2.5 * mm), _p(note, self.styles["note"])]
        template.build(story, canvasmaker=lambda *a, **k: _NumberedCanvas(*a, statement=self, **k))
        return buffer.getvalue()


def render_statement(document: StatementDocument) -> bytes:
    return StatementRenderer(document).render()
