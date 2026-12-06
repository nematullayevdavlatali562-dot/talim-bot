import fitz
import html
import re


def safe_filename(topic, task_name):
    """Fayl nomi uchun xavfsiz nom."""
    clean = re.sub(r'[^\w\s-]', '', topic, flags=re.UNICODE)
    clean = re.sub(r'\s+', '_', clean).strip('_')[:50]
    return f"{clean or task_name}.pdf"


def _html_box(page, rect, html_str):
    """HTML matnni box ichiga unicode bilan joylashtirish."""
    try:
        return page.insert_htmlbox(rect, html_str)
    except Exception:
        text = re.sub(r'<[^>]+>', '', html_str)
        text = html.unescape(text)
        return page.insert_textbox(rect, text, fontsize=10, fontname="helv")


def parse_slides(text):
    """Slayd matnini MOSLASHUVCHAN ajratish.
    AI formati buzsa ham (## yo'q, --- yo'q) to'g'ri ajratadi."""
    # "Slayd N:" oldidan yangi qator qo'shish (agar yo'q bo'lsa)
    text = re.sub(r'(?<!\n)(?=Slayd\s+\d+\s*[:.])', '\n', text, flags=re.IGNORECASE)

    slides = []
    cur_title = ""
    cur_body = []

    def _flush():
        if cur_title or cur_body:
            slides.append((cur_title, cur_body[:]))

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue

        # "---" yoki "----" — slayd ajratgich
        if re.match(r'^-{3,}$', s):
            _flush()
            cur_title, cur_body = "", []
            continue

        # "## Slayd N: title" yoki "Slayd N: title" yoki "Slayd N. title"
        m = re.match(r'^#*\s*Slayd\s+\d+\s*[:.\-]\s*(.*)$', s, re.IGNORECASE)
        if m:
            _flush()
            cur_title = m.group(1).strip()
            cur_body = []
            continue

        # "## title" yoki "# title"
        if s.startswith('#'):
            _flush()
            cur_title = s.lstrip('#').strip()
            cur_body = []
            continue

        # Yolg'iz raqam (artefakt) — o'tkazib yuborish
        if s.isdigit():
            continue

        # Bullet
        if s.startswith(('- ', '• ', '* ')):
            cur_body.append('• ' + s.lstrip('-•* ').strip())
        else:
            cur_body.append(s)

    _flush()

    # Birinchi slaydda sarlavha bo'lmasa — "Kirish"
    if slides and not slides[0][0]:
        slides[0] = ("Kirish", slides[0][1])

    return slides


def parse_blocks(text):
    """Matnni (title, [content_lines]) bloklariga ajratish."""
    blocks = []
    cur_title = None
    cur_content = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if cur_title is not None or cur_content:
                blocks.append((cur_title, cur_content))
            cur_title = s.lstrip("#").strip()
            cur_content = []
        elif s.startswith("- "):
            cur_content.append("• " + s[2:].strip())
        else:
            cur_content.append(s)
    if cur_title is not None or cur_content:
        blocks.append((cur_title, cur_content))
    return blocks


def _title_page(doc, task_name, topic, W, H):
    """Titul sahifasi."""
    page = doc.new_page(width=W, height=H)
    page.draw_rect(fitz.Rect(0, 0, W, 12),
                   color=(0.1, 0.4, 0.7), fill=(0.1, 0.4, 0.7))
    page.draw_rect(fitz.Rect(0, H - 12, W, H),
                   color=(0.1, 0.4, 0.7), fill=(0.1, 0.4, 0.7))

    _html_box(page, fitz.Rect(50, H * 0.28, W - 50, H * 0.42),
              f'<div style="font-size:26px;color:#1a5490;'
              f'text-align:center;font-weight:bold;">'
              f'{html.escape(task_name)}</div>')

    _html_box(page, fitz.Rect(50, H * 0.45, W - 50, H * 0.75),
              f'<div style="font-size:20px;color:#333;'
              f'text-align:center;line-height:1.5;">'
              f'{html.escape(topic)}</div>')

    _html_box(page, fitz.Rect(50, H - 80, W - 50, H - 30),
              '<div style="font-size:11px;color:#888;'
              'text-align:center;">Homework pro</div>')
    return page


def _slide_page(doc, title, body_lines, W, H, num):
    """SLAYD sahifasi — ko'k sarlavha paneli bilan."""
    page = doc.new_page(width=W, height=H)

    # Yuqori ko'k panel
    page.draw_rect(fitz.Rect(0, 0, W, 70),
                   color=(0.1, 0.4, 0.7), fill=(0.1, 0.4, 0.7))
    # Pastki ko'k chiziq
    page.draw_rect(fitz.Rect(0, H - 8, W, H),
                   color=(0.1, 0.4, 0.7), fill=(0.1, 0.4, 0.7))

    if title:
        _html_box(page, fitz.Rect(40, 15, W - 40, 60),
                  f'<div style="font-size:22px;color:#ffffff;'
                  f'font-weight:bold;">{html.escape(title)}</div>')

    body_html = "".join(
        f'<p style="font-size:14px;line-height:1.6;'
        f'margin:8px 0;color:#222;">{html.escape(line)}</p>'
        for line in body_lines)
    _html_box(page, fitz.Rect(50, 95, W - 50, H - 50),
              f'<div>{body_html}</div>')

    if num:
        _html_box(page, fitz.Rect(W - 80, H - 40, W - 20, H - 15),
                  f'<div style="font-size:10px;color:#ffffff;'
                  f'text-align:right;">{num}</div>')
    return page


def _text_page(doc, W, H, num):
    """Oddiy matn sahifasi (portret)."""
    page = doc.new_page(width=W, height=H)
    page.draw_rect(fitz.Rect(0, 0, W, 6),
                   color=(0.1, 0.4, 0.7), fill=(0.1, 0.4, 0.7))
    _html_box(page, fitz.Rect(50, H - 30, W - 50, H - 10),
              f'<div style="font-size:9px;color:#999;'
              f'text-align:center;">Homework pro · {num}</div>')
    return page


def build_pdf(task_name, topic, text, slides=False):
    """PDF yaratish. slides=True → landscape slayd formati."""
    doc = fitz.open()

    if slides:
        W, H = 842, 595  # A4 landscape
        _title_page(doc, task_name, topic, W, H)
        for i, (title, body) in enumerate(parse_slides(text), 1):
            _slide_page(doc, title, body, W, H, i)
    else:
        W, H = 595, 842  # A4 portrait
        _title_page(doc, task_name, topic, W, H)
        blocks = parse_blocks(text)
        if not blocks:
            return doc.tobytes()

        page = _text_page(doc, W, H, 1)
        y = 50
        margin = 45
        max_y = H - 40
        page_num = 2

        for title, content in blocks:
            if title:
                if y + 50 > max_y:
                    page = _text_page(doc, W, H, page_num)
                    page_num += 1
                    y = 50
                _html_box(page, fitz.Rect(margin, y, W - margin, y + 40),
                          f'<div style="font-size:15px;color:#1a5490;'
                          f'font-weight:bold;">{html.escape(title)}</div>')
                y += 40

            for line in content:
                if y + 25 > max_y:
                    page = _text_page(doc, W, H, page_num)
                    page_num += 1
                    y = 50
                h = 15 + (len(line) // 70) * 15
                _html_box(page, fitz.Rect(margin, y, W - margin,
                                          min(y + h, max_y)),
                          f'<p style="font-size:10.5px;line-height:1.5;'
                          f'margin:0;color:#222;">{html.escape(line)}</p>')
                y += h + 5

    return doc.tobytes() 