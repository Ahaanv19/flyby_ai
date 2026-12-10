"""
Flyby AI — the work-experience certification letter (PDF).

Built with ReportLab from the employee's record at the moment it's generated:
their name and role, and the hours an admin certified week by week on the
console's Employees page. Nothing in it is estimated. The letter is signed
electronically (typed signature, labelled as such), never with a pasted image
of a handwritten one.
"""

import io
import math
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (Flowable, Image, KeepTogether, Paragraph, SimpleDocTemplate,
                                Spacer, Table, TableStyle)

BRAND = "Flyby AI"
PROGRAM = "Work Experience Program"
BLUE = colors.HexColor("#4084E5")       # wordmark blue
DEEP = colors.HexColor("#2563EB")
INK = colors.HexColor("#0F172A")
MUTED = colors.HexColor("#64748B")
LINE = colors.HexColor("#E2E8F0")
TINT = colors.HexColor("#EEF4FD")
GREEN = colors.HexColor("#166534")

MARGIN = 0.85 * inch

_body = ParagraphStyle("body", fontName="Helvetica", fontSize=11, leading=16.5, textColor=INK, alignment=TA_LEFT)
_muted = ParagraphStyle("muted", parent=_body, fontSize=9.5, leading=14, textColor=MUTED)
_title = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=23, leading=28, textColor=INK)
_subtitle = ParagraphStyle("subtitle", fontName="Helvetica", fontSize=11, leading=15, textColor=MUTED)
_eyebrow = ParagraphStyle("eyebrow", fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=BLUE)
_section = ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=MUTED)
_stat_label = ParagraphStyle("statlabel", fontName="Helvetica-Bold", fontSize=7.5, leading=10, textColor=MUTED)
_stat_value = ParagraphStyle("statvalue", fontName="Helvetica-Bold", fontSize=19, leading=23, textColor=DEEP)
_stat_small = ParagraphStyle("statsmall", parent=_stat_value, fontSize=13, leading=23)
_cell = ParagraphStyle("cell", fontName="Helvetica", fontSize=9.5, leading=12, textColor=INK)
_sig = ParagraphStyle("sig", fontName="Times-Italic", fontSize=21, leading=24, textColor=INK)
_sig_name = ParagraphStyle("signame", fontName="Helvetica-Bold", fontSize=10.5, leading=14, textColor=INK)
_sig_line = ParagraphStyle("sigline", fontName="Helvetica", fontSize=9.5, leading=13, textColor=MUTED)


def _spaced(text):
    """Letter-spaced caps for small labels."""
    return "&nbsp;".join(escape(text.upper()))


def _article(word):
    return "an" if word[:1].lower() in "aeiou" else "a"


def _plural_hours(hours):
    return f"{hours} hour" if hours == "1" else f"{hours} hours"


class _Seal(Flowable):
    """A round 'certified' seal in Flyby blue, drawn (no image needed)."""

    def __init__(self, size=1.25 * inch, ring_text="FLYBY AI · WORK EXPERIENCE · CERTIFIED · "):
        super().__init__()
        self.size = size
        self.ring_text = ring_text
        self.width = self.height = size

    def draw(self):
        c = self.canv
        r = self.size / 2
        c.saveState()
        c.translate(r, r)
        c.setStrokeColor(BLUE)
        c.setLineWidth(2.2)
        c.circle(0, 0, r - 1.2, stroke=1, fill=0)
        c.setLineWidth(0.8)
        c.circle(0, 0, r - 15, stroke=1, fill=0)
        c.setFillColor(TINT)
        c.circle(0, 0, r - 17, stroke=0, fill=1)
        # Ring text, one character at a time around the circle.
        c.setFillColor(BLUE)
        c.setFont("Helvetica-Bold", 7.2)
        text = self.ring_text
        radius = r - 10.5
        step = 360.0 / len(text)
        for index, char in enumerate(text):
            angle = 90 - index * step
            c.saveState()
            c.rotate(angle)
            c.translate(radius, 0)
            c.rotate(-90)
            c.drawCentredString(0, -2.5, char)
            c.restoreState()
        # Centre: a check mark and CERTIFIED.
        c.setFillColor(BLUE)
        c.setFont("ZapfDingbats", 17)
        c.drawCentredString(0, 2, "✔")
        c.setFont("Helvetica-Bold", 7.4)
        c.drawCentredString(0, -10, "CERTIFIED")
        c.restoreState()


def _page_frame(number, contact_email):
    def draw(canvas, doc):
        width, height = LETTER
        canvas.saveState()
        # Brand band across the very top.
        canvas.setFillColor(BLUE)
        canvas.rect(0, height - 7, width, 7, stroke=0, fill=1)
        # Footer.
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.6)
        canvas.line(MARGIN, 0.72 * inch, width - MARGIN, 0.72 * inch)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 0.52 * inch,
                          f"{BRAND} · flybyai.net · Verify this letter: {contact_email}")
        canvas.drawRightString(width - MARGIN, 0.52 * inch, f"Certificate No. {number} · Page {doc.page}")
        canvas.restoreState()
    return draw


def build_certificate_pdf(*, name, role, total_hours, weeks, issued_on, number,
                          signer_name, signer_title, contact_email, logo_path=None):
    """
    The letter as PDF bytes.

    ``total_hours``: display string ("42.5"). ``weeks``: [(week_number, "12.5"), ...]
    for every logged week. ``issued_on``: display date ("December 10, 2026").
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=LETTER, leftMargin=MARGIN, rightMargin=MARGIN,
                            topMargin=0.6 * inch, bottomMargin=0.9 * inch,
                            title=f"Work Experience Certification — {name}", author=BRAND,
                            subject=f"{BRAND} {PROGRAM}: certification of hours", creator=BRAND)
    usable = doc.width - 12          # the frame keeps 6pt padding each side; tables line up with text
    story = []

    # Letterhead: wordmark left, program + certificate number right.
    logo = Image(logo_path, width=1.55 * inch, height=1.55 * inch * 392 / 1228) if logo_path else \
        Paragraph(f'<font color="#4084E5"><b>{BRAND}</b></font>', _title)
    head_right = [Paragraph(_spaced(PROGRAM), ParagraphStyle("hr", parent=_eyebrow, alignment=2)),
                  Spacer(1, 3),
                  Paragraph(f"Certificate No. {escape(number)}", ParagraphStyle("hr2", parent=_muted, alignment=2))]
    head = Table([[logo, head_right]], colWidths=[usable * 0.5, usable * 0.5])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("LINEBELOW", (0, 0), (-1, 0), 1.6, BLUE),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 12)]))
    story += [head, Spacer(1, 18)]

    story += [Paragraph("Certificate of Work Experience", _title), Spacer(1, 4),
              Paragraph(f"Official verification of hours completed with {BRAND}", _subtitle), Spacer(1, 16),
              Paragraph(f"Date of issue: <b>{escape(issued_on)}</b>", _body), Spacer(1, 10),
              Paragraph("To whom it may concern,", _body), Spacer(1, 10)]

    weeks = sorted(weeks)
    week_word = "week" if len(weeks) == 1 else "weeks"
    statement = (
        f"This letter certifies that <b>{escape(name)}</b> has served with {BRAND} as {_article(role)} "
        f"<b>{escape(role)}</b> in our {PROGRAM}. As of <b>{escape(issued_on)}</b>, {escape(name)} has completed "
        f"a total of <b>{escape(_plural_hours(total_hours))}</b> of work experience, logged across "
        f"{len(weeks)} {week_word} and certified by {BRAND}.")
    story += [Paragraph(statement, _body), Spacer(1, 14)]

    # Three stat tiles.
    def tile(label, value, style=_stat_value):
        return [Paragraph(_spaced(label), _stat_label), Spacer(1, 3), Paragraph(escape(value), style)]
    tiles = Table([[tile("Certified hours", total_hours), tile("Weeks logged", str(len(weeks))),
                    tile("Date of certification", issued_on, _stat_small)]],
                  colWidths=[usable / 3] * 3)
    tiles.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TINT), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 14), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LINEBEFORE", (1, 0), (-1, 0), 0.8, colors.white),
        ("ROUNDEDCORNERS", [8, 8, 8, 8]),
    ]))
    story += [tiles, Spacer(1, 16)]

    # Hours by week: three columns, or five when there are many weeks so the
    # letter and its signature stay on one page.
    if weeks:
        compact = len(weeks) > 12
        ncols = 5 if compact else 3
        gap = 14 if compact else 22
        per_column = math.ceil(len(weeks) / ncols)
        cell = ParagraphStyle("c", parent=_cell, fontSize=9 if compact else 9.5, leading=11 if compact else 12)
        right = ParagraphStyle("r", parent=cell, alignment=2)
        pad = 2.5 if compact else 4
        columns = [weeks[i * per_column:(i + 1) * per_column] for i in range(ncols)]
        part = (usable - (ncols - 1) * gap) / ncols
        widths, grid = [], []
        for index in range(ncols):
            widths += [part * 0.56, part * 0.44] + ([gap] if index < ncols - 1 else [])
        for row in range(per_column):
            cells = []
            for index, column in enumerate(columns):
                if row < len(column):
                    week, hours = column[row]
                    cells += [Paragraph(f"Week {week}", cell), Paragraph(f"<b>{escape(hours)} h</b>", right)]
                else:
                    cells += ["", ""]
                if index < ncols - 1:
                    cells.append("")   # gutter
            grid.append(cells)
        table = Table(grid, colWidths=widths)
        style = [("TOPPADDING", (0, 0), (-1, -1), pad), ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
                 ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]
        for index in range(ncols):
            first = index * 3
            for row, cells in enumerate(grid):
                if cells[first] != "":
                    style.append(("LINEBELOW", (first, row), (first + 1, row), 0.5, LINE))
        table.setStyle(TableStyle(style))
        story += [KeepTogether([Paragraph(_spaced("Certified hours by week"), _section), Spacer(1, 6), table]),
                  Spacer(1, 12 if compact else 16)]

    story += [Paragraph(
        f"Each week's hours were reviewed and certified by {BRAND} when they were logged. {BRAND} builds "
        f"software that plans, books and manages business travel. To verify this letter, contact "
        f"{escape(contact_email)} and quote certificate number {escape(number)}.", _muted), Spacer(1, 16)]

    # Signature block with the seal beside it.
    signature = [Paragraph("Sincerely,", _body), Spacer(1, 6),
                 Paragraph(escape(signer_name), _sig),
                 Spacer(1, 5),
                 Table([[""]], colWidths=[2.9 * inch], rowHeights=[2],
                       style=TableStyle([("LINEABOVE", (0, 0), (-1, -1), 0.8, INK)]), hAlign="LEFT"),
                 Spacer(1, 2),
                 Paragraph(escape(signer_name), _sig_name),
                 Paragraph(f"{escape(signer_title)}, {BRAND}", _sig_line),
                 Spacer(1, 3),
                 Paragraph(f"Signed electronically on {escape(issued_on)}", _sig_line)]
    block = Table([[signature, _Seal()]], colWidths=[usable - 1.45 * inch, 1.45 * inch])
    block.setStyle(TableStyle([("VALIGN", (0, 0), (0, 0), "TOP"), ("VALIGN", (1, 0), (1, 0), "BOTTOM"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                               ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    story.append(KeepTogether([block]))

    frame = _page_frame(number, contact_email)
    doc.build(story, onFirstPage=frame, onLaterPages=frame)
    return buffer.getvalue()
