"""AI matnidan zamonaviy dizayndagi PDF yaratadi (fpdf2 + DejaVu shrifti, o'zbek va kirill harflari bilan)."""
import os
import re
from datetime import date

from fpdf import FPDF
from fontTools.ttLib import TTFont

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
FONT_REGULAR = os.path.join(FONT_DIR, "DejaVuSans.ttf")
FONT_BOLD = os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")

# Shriftlarning ikkalasida ham bor belgilar. Bo'lmaganlari (masalan emoji) PDF dan olib tashlanadi.
_SUPPORTED = set(TTFont(FONT_REGULAR)["cmap"].getBestCmap()) & set(TTFont(FONT_BOLD)["cmap"].getBestCmap())
_REPLACE = {"\u2011": "-", "\u00a0": " ", "\u200b": "", "\u2060": "", "\ufeff": ""}

_BULLET_RE = re.compile(r"^\s*[-*•●▪]\s+")
_SLIDE_RE = re.compile(r"^\s*(slayd|slide|слайд)\s*\d+\s*[:.)-]", re.IGNORECASE)
_SLIDE_PREFIX_RE = re.compile(r"^\s*(slayd|slide|слайд)\s*\d+\s*[:.)-]\s*", re.IGNORECASE)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")

# --- Ranglar ---
DARK = (30, 41, 59)        # asosiy matn
MUTED = (100, 116, 139)    # ikkinchi darajali matn
LIGHT = (241, 245, 249)    # och fon
WHITE = (255, 255, 255)
THEMES = {
    "Nazorat ishi": (13, 148, 136),   # firuza
    "Slayd": (99, 102, 241),          # indigo
    "Referat": (37, 99, 235),         # ko'k
}
DEFAULT_THEME = (37, 99, 235)


def _mix(color, other, t):
    """Ikki rangni aralashtiradi (t=0 -> color, t=1 -> other)."""
    return tuple(round(c + (o - c) * t) for c, o in zip(color, other))


def clean(text: str) -> str:
    for a, b in _REPLACE.items():
        text = text.replace(a, b)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    return "".join(ch for ch in text if ch in "\n\t" or ord(ch) in _SUPPORTED)


def parse_blocks(raw: str):
    """Matnni (tur, matn) bloklariga ajratadi: h1, h2, h3, slide, bullet, para, break, blank."""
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
            if _SLIDE_RE.match(text.replace("**", "")):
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
    header_text = ""
    accent = DEFAULT_THEME
    slides = False

    def header(self):
        if self.page_no() == 1 or self.slides:
            return
        self.set_fill_color(*self.accent)
        self.rect(0, 0, self.w, 2.2, style="F")
        self.set_xy(self.l_margin, 7)
        self.set_font("DejaVu", "", 8)
        self.set_text_color(*MUTED)
        self.cell(self.w - self.l_margin - self.r_margin, 5, self.header_text, align="R")
        self.set_draw_color(*_mix(MUTED, WHITE, 0.7))
        self.set_line_width(0.2)
        self.line(self.l_margin, 13.5, self.w - self.r_margin, 13.5)
        self.set_y(self.t_margin)

    def footer(self):
        if self.page_no() == 1:
            return
        if self.slides:
            return  # slaydlarda raqam yuqori o'ng burchakda chiziladi
        self.set_y(-13)
        self.set_font("DejaVu", "B", 8.5)
        self.set_text_color(*self.accent)
        self.cell(0, 6, str(self.page_no()), align="C")


def _new_pdf(orientation: str, header: str, accent, slides: bool) -> _PDF:
    pdf = _PDF(orientation=orientation, unit="mm", format="A4")
    pdf.header_text = clean(header)[:90]
    pdf.accent = accent
    pdf.slides = slides
    pdf.add_font("DejaVu", "", FONT_REGULAR)
    pdf.add_font("DejaVu", "B", FONT_BOLD)
    if slides:
        pdf.set_margins(30, 22, 22)
        pdf.set_auto_page_break(True, margin=16)
    else:
        pdf.set_margins(22, 20, 22)
        pdf.set_auto_page_break(True, margin=20)
    pdf.set_title(clean(header)[:120])
    pdf.set_creator("talim-bot")
    return pdf


def _write(pdf: FPDF, text: str, size: float, bold=False, align="L", gap=1.5, indent=0.0,
           color=DARK, line=0.52, width=None):
    pdf.set_font("DejaVu", "B" if bold else "", size)
    pdf.set_text_color(*color)
    pdf.set_x(pdf.l_margin + indent)
    w = width or (pdf.w - pdf.l_margin - pdf.r_margin - indent)
    pdf.multi_cell(w, size * line, text, align=align, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(gap)


def _bullet(pdf: FPDF, text: str, size: float, accent, indent=2.0, gap=1.2, square=False):
    """Rangli belgili ro'yxat bandi."""
    if pdf.get_y() + size * 0.6 > pdf.page_break_trigger:
        pdf.add_page()
    y = pdf.get_y()
    d = size * 0.17
    x = pdf.l_margin + indent
    pdf.set_fill_color(*accent)
    cy = y + size * 0.26 - d / 2
    if square:
        pdf.rect(x, cy, d, d, style="F", round_corners=True, corner_radius=d * 0.25)
    else:
        pdf.ellipse(x, cy, d, d, style="F")
    _write(pdf, text, size, indent=indent + d + size * 0.22, gap=gap)


def _cover(pdf: _PDF, kind: str, topic: str):
    """Muqova: rangli yuqori qism, bezak doiralari, sarlavha va sana."""
    accent = pdf.accent
    pdf.add_page()
    W, H = pdf.w, pdf.h
    band = H * (0.62 if pdf.slides else 0.58)

    pdf.set_fill_color(*accent)
    pdf.rect(0, 0, W, band, style="F")
    # Bezak doiralari (shaffof)
    with pdf.local_context(fill_opacity=0.12):
        pdf.set_fill_color(*WHITE)
        pdf.ellipse(W * 0.62, -H * 0.12, W * 0.55, W * 0.55, style="F")
        pdf.ellipse(W * 0.80, band * 0.55, W * 0.28, W * 0.28, style="F")
    with pdf.local_context(fill_opacity=0.18):
        pdf.set_fill_color(*_mix(accent, (0, 0, 0), 0.35))
        pdf.ellipse(-W * 0.12, band * 0.70, W * 0.32, W * 0.32, style="F")

    left = 24 if not pdf.slides else 32
    width = W - left * 2

    # Turi (yorliq)
    label = clean(kind).upper()
    pdf.set_font("DejaVu", "B", 10)
    lw = pdf.get_string_width(label) + 12
    pdf.set_fill_color(*WHITE)
    y_label = band * 0.36
    pdf.rect(left, y_label, lw, 9, style="F", round_corners=True, corner_radius=4.5)
    pdf.set_xy(left, y_label)
    pdf.set_text_color(*accent)
    pdf.cell(lw, 9, label, align="C")

    # Sarlavha
    pdf.set_xy(left, y_label + 15)
    pdf.set_font("DejaVu", "B", 30 if pdf.slides else 26)
    pdf.set_text_color(*WHITE)
    pdf.multi_cell(width, (30 if pdf.slides else 26) * 0.5, clean(topic), align="L",
                   new_x="LMARGIN", new_y="NEXT")

    # Pastki qism
    pdf.set_fill_color(*accent)
    pdf.rect(left, band + 16, 18, 1.6, style="F", round_corners=True, corner_radius=0.8)
    pdf.set_xy(left, band + 22)
    pdf.set_font("DejaVu", "", 11)
    pdf.set_text_color(*MUTED)
    pdf.cell(width, 6, "Sana: " + date.today().strftime("%d.%m.%Y"))


def _render_document(pdf: _PDF, blocks):
    accent = pdf.accent
    pdf.add_page()
    prev_blank = True
    first_heading = True
    for kind, text in blocks:
        if kind == "blank":
            if not prev_blank:
                pdf.ln(1.5)
            prev_blank = True
            continue
        prev_blank = False
        if kind == "break":
            pdf.ln(2)
        elif kind in ("h1", "slide", "h2"):
            if pdf.get_y() > pdf.h * 0.78:
                pdf.add_page()
            if not first_heading:
                pdf.ln(4)
            first_heading = False
            _write(pdf, text, 15 if kind != "h2" else 13.5, bold=True, color=accent, gap=1)
            pdf.set_fill_color(*accent)
            pdf.rect(pdf.l_margin, pdf.get_y() + 0.5, 14, 1.1, style="F", round_corners=True, corner_radius=0.55)
            pdf.ln(5)
        elif kind == "h3":
            pdf.ln(1)
            _write(pdf, text, 12, bold=True, color=DARK, gap=1.2)
        elif kind == "bullet":
            _bullet(pdf, text, 11.3, accent, indent=3)
        else:
            _write(pdf, text, 11.3, align="J", gap=2)


def _render_slides(pdf: _PDF, blocks):
    accent = pdf.accent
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

    total = len(slides)
    for n, slide in enumerate(slides, 1):
        pdf.add_page()
        W, H = pdf.w, pdf.h
        # Fon va chap rangli chiziq
        pdf.set_fill_color(*_mix(LIGHT, WHITE, 0.4))
        pdf.rect(0, 0, W, H, style="F")
        pdf.set_fill_color(*accent)
        pdf.rect(0, 0, 9, H, style="F")
        with pdf.local_context(fill_opacity=0.07):
            pdf.set_fill_color(*accent)
            pdf.ellipse(W - 70, H - 60, 110, 110, style="F")
        # Raqam belgisi
        badge = f"{n} / {total}"
        pdf.set_font("DejaVu", "B", 10)
        bw = pdf.get_string_width(badge) + 10
        pdf.set_fill_color(*accent)
        pdf.rect(W - pdf.r_margin - bw, 12, bw, 8, style="F", round_corners=True, corner_radius=4)
        pdf.set_xy(W - pdf.r_margin - bw, 12)
        pdf.set_text_color(*WHITE)
        pdf.cell(bw, 8, badge, align="C")

        pdf.set_y(pdf.t_margin + 4)
        first = True
        for kind, text in slide:
            if first and kind in ("slide", "h1", "h2", "h3", "para"):
                title = _SLIDE_PREFIX_RE.sub("", text) or text
                _write(pdf, title, 26, bold=True, color=DARK, gap=2, width=W - pdf.l_margin - pdf.r_margin - bw - 6)
                pdf.set_fill_color(*accent)
                pdf.rect(pdf.l_margin, pdf.get_y() + 1, 22, 1.8, style="F", round_corners=True, corner_radius=0.9)
                pdf.ln(10)
                first = False
                continue
            first = False
            if kind == "bullet":
                _bullet(pdf, text, 17, accent, indent=1, gap=4, square=True)
            elif kind in ("h1", "h2", "h3", "slide"):
                _write(pdf, text, 19, bold=True, color=accent, gap=3)
            else:
                _write(pdf, text, 16, color=DARK, gap=3)


def build_pdf(kind: str, topic: str, raw_text: str, slides: bool = False) -> bytes:
    accent = THEMES.get(kind, DEFAULT_THEME)
    pdf = _new_pdf("L" if slides else "P", f"{kind} · {topic}", accent, slides)
    blocks = parse_blocks(raw_text)
    _cover(pdf, kind, topic)
    if slides:
        _render_slides(pdf, blocks)
    else:
        _render_document(pdf, blocks)
    return bytes(pdf.output())


def safe_filename(topic: str, kind: str) -> str:
    base = re.sub(r"[^\w\- ]+", "", topic, flags=re.UNICODE).strip().replace(" ", "_")[:50]
    return f"{kind.replace(' ', '_')}_{base or 'hujjat'}.pdf"
