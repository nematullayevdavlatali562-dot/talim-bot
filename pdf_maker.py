"""AI matnidan PDF yaratadi (fpdf2 + DejaVu shrifti, o'zbek va kirill harflari bilan)."""
import os
import re
from datetime import date

from fpdf import FPDF
from fontTools.ttLib import TTFont

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
FONT_REGULAR = os.path.join(FONT_DIR, "DejaVuSans.ttf")
FONT_BOLD = os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")

# Shriftda bor belgilar. Bo'lmaganlari (masalan emoji) PDF dan olib tashlanadi.
_SUPPORTED = set(TTFont(FONT_REGULAR)["cmap"].getBestCmap()) & set(TTFont(FONT_BOLD)["cmap"].getBestCmap())
_REPLACE = {"\u2011": "-", "\u00a0": " ", "\u200b": "", "\u2060": "", "\ufeff": ""}

_BULLET_RE = re.compile(r"^\s*[-*•●▪]\s+")
_SLIDE_RE = re.compile(r"^\s*(slayd|slide|слайд)\s*\d+\s*[:.)-]", re.IGNORECASE)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def clean(text: str) -> str:
    for a, b in _REPLACE.items():
        text = text.replace(a, b)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    return "".join(ch for ch in text if ch in "\n\t" or ord(ch) in _SUPPORTED)


def parse_blocks(raw: str):
    """Matnni (tur, matn) bloklariga ajratadi: h1, h2, h3, bullet, para, break, blank."""
    blocks = []
    for line in raw.replace("\r", "").split("\n"):
        s = line.strip()
        if not s:
            blocks.append(("blank", ""))
            continue
        if re.fullmatch(r"[-*_=]{3,}", s):
            blocks.append(("break", ""))
            continue
        if _TABLE_SEP_RE.match(s) and "-" in s:
            continue
        if s.startswith("|"):
            s = " | ".join(c.strip() for c in s.strip("|").split("|"))
        if s.startswith("#"):
            level = min(len(s) - len(s.lstrip("#")), 3)
            text = s.lstrip("#").strip()
            if _SLIDE_RE.match(text):
                blocks.append(("slide", text))
            elif text:
                blocks.append((f"h{level}", text))
            continue
        if _SLIDE_RE.match(s.replace("**", "")):
            blocks.append(("slide", s))
            continue
        if _BULLET_RE.match(s):
            blocks.append(("bullet", _BULLET_RE.sub("", s)))
            continue
        # Butun qator qalin bo'lsa (masalan **Kirish**), sarlavha deb olamiz
        if s.startswith("**") and s.endswith("**") and len(s) < 120:
            blocks.append(("h2", s.strip("*").strip()))
            continue
        blocks.append(("para", s))
    return [(kind, clean(text)) for kind, text in blocks]


class _PDF(FPDF):
    footer_text = ""

    def footer(self):
        if self.page_no() == 1:
            return
        self.set_y(-12)
        self.set_font("DejaVu", "", 8)
        self.set_text_color(130, 130, 130)
        self.cell(0, 8, f"{self.footer_text}   {self.page_no()}", align="R")
        self.set_text_color(0, 0, 0)


def _new_pdf(orientation: str, footer: str) -> _PDF:
    pdf = _PDF(orientation=orientation, unit="mm", format="A4")
    pdf.footer_text = clean(footer)[:80]
    pdf.add_font("DejaVu", "", FONT_REGULAR)
    pdf.add_font("DejaVu", "B", FONT_BOLD)
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_margins(20, 18, 20)
    pdf.set_title(clean(footer)[:120])
    return pdf


def _write(pdf: FPDF, text: str, size: float, bold=False, align="L", gap=1.5, indent=0.0):
    pdf.set_font("DejaVu", "B" if bold else "", size)
    pdf.set_x(pdf.l_margin + indent)
    pdf.multi_cell(pdf.w - pdf.l_margin - pdf.r_margin - indent, size * 0.5, text,
                   align=align, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(gap)


def _title_page(pdf: FPDF, kind: str, topic: str):
    pdf.add_page()
    pdf.ln(pdf.h * 0.25)
    _write(pdf, kind.upper(), 26, bold=True, align="C", gap=8)
    _write(pdf, clean(topic), 18, bold=True, align="C", gap=20)
    _write(pdf, date.today().strftime("%d.%m.%Y"), 11, align="C")


def _render_document(pdf: FPDF, blocks):
    pdf.add_page()
    prev_blank = True
    for kind, text in blocks:
        if kind == "blank":
            if not prev_blank:
                pdf.ln(2)
            prev_blank = True
            continue
        prev_blank = False
        if kind == "break":
            pdf.ln(3)
        elif kind in ("h1", "slide"):
            if pdf.get_y() > pdf.h * 0.75:
                pdf.add_page()
            pdf.ln(3)
            _write(pdf, text, 16, bold=True, gap=3)
        elif kind == "h2":
            if pdf.get_y() > pdf.h * 0.8:
                pdf.add_page()
            pdf.ln(2)
            _write(pdf, text, 13.5, bold=True, gap=2)
        elif kind == "h3":
            _write(pdf, text, 12, bold=True, gap=1.5)
        elif kind == "bullet":
            _write(pdf, "• " + text, 11.5, indent=5)
        else:
            _write(pdf, text, 11.5, align="J")


def _render_slides(pdf: FPDF, blocks):
    # Har bir slayd alohida sahifa: "---" yoki "Slayd N:" sarlavhasi yangi slayd boshlaydi
    slides, cur = [], []
    for kind, text in blocks:
        if kind == "break" or (kind == "slide" and cur):
            if cur:
                slides.append(cur)
            cur = [] if kind == "break" else [(kind, text)]
            continue
        if kind != "blank":
            cur.append((kind, text))
    if cur:
        slides.append(cur)

    for slide in slides:
        pdf.add_page()
        first = True
        for kind, text in slide:
            if first and kind in ("slide", "h1", "h2", "h3", "para"):
                title = re.sub(r"^\s*(slayd|slide|слайд)\s*\d+\s*[:.)-]\s*", "", text, flags=re.IGNORECASE) or text
                pdf.set_fill_color(33, 87, 163)
                pdf.rect(0, 0, pdf.w, 6, style="F")
                pdf.ln(6)
                _write(pdf, title, 26, bold=True, gap=8)
                first = False
                continue
            first = False
            if kind == "bullet":
                _write(pdf, "• " + text, 17, indent=4, gap=3)
            elif kind in ("h1", "h2", "h3", "slide"):
                _write(pdf, text, 19, bold=True, gap=3)
            else:
                _write(pdf, text, 16, gap=3)


def build_pdf(kind: str, topic: str, raw_text: str, slides: bool = False) -> bytes:
    pdf = _new_pdf("L" if slides else "P", f"{kind}: {topic}")
    blocks = parse_blocks(raw_text)
    _title_page(pdf, kind, topic)
    if slides:
        _render_slides(pdf, blocks)
    else:
        _render_document(pdf, blocks)
    return bytes(pdf.output())


def safe_filename(topic: str, kind: str) -> str:
    base = re.sub(r"[^\w\- ]+", "", topic, flags=re.UNICODE).strip().replace(" ", "_")[:50]
    return f"{kind}_{base or 'hujjat'}.pdf"
