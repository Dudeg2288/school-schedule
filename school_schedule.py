#!/usr/bin/env python3
"""
Парсер PDF «Замена в расписании» школы -> schedule.json для виджета Scriptable.

PDF — это полное расписание на день, где замены выделены жёлтой заливкой / красным текстом.
Таблицы классов идут блоками: подпись класса стоит НАД своей таблицей, а блок может
разрываться между страницами. Поэтому страницы читаются подряд как одна длинная лента.

Использование:
  python school_schedule.py zamena.pdf --cls 11.1 --group 2 --date 2026-12-03 -o schedule.json
  python school_schedule.py zamena.pdf --list          # какие классы нашлись
  python school_schedule.py --fetch --cls 11.1 --group 2 -o schedule.json   # скачать с сайта школы
"""
import argparse
import html.parser
import io
import json
import re
import sys
import urllib.request
from datetime import date, datetime

import pdfplumber

SCHEDULE_PAGE = "https://co-kudrovo-r41.gosweb.gosuslugi.ru/glavnoe/raspisanie/"
BUILDING_HINT = "Березов"          # «(Березовая 1)» — здание 5–11 классов

BELLS = [
    ("08:00", "08:40"), ("08:55", "09:35"), ("09:50", "10:30"), ("10:40", "11:20"),
    ("11:40", "12:20"), ("12:40", "13:20"), ("13:30", "14:10"), ("14:30", "15:10"),
    ("15:25", "16:05"), ("16:20", "17:00"), ("17:15", "17:55"), ("18:05", "18:45"),
]
START_TO_N = {s.replace(":", "."): i + 1 for i, (s, e) in enumerate(BELLS)}
END_TO_N = {e.replace(":", "."): i + 1 for i, (s, e) in enumerate(BELLS)}

CLASS_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.?$")
TIME_START_RE = re.compile(r"^(\d{2}\.\d{2})-$")
TIME_END_RE = re.compile(r"^(\d{2}\.\d{2})$")
ROOM_RE = re.compile(r"^\d\.\d\.\d{2}(-\d)?\.?$")
ROOM_WORDS = {"ОФЛАЙН", "Артзона"}
INITIALS_RE = re.compile(r"^[А-ЯЁ]\.([А-ЯЁ]\.)?$")

# Слова, которые в узких ячейках переносятся посреди слова («Английски/й язык»)
KNOWN_WORDS = {
    "Английский", "Информатика", "Технология", "Робототехника", "Обществознание",
    "Экономика", "Литература", "Математика", "География", "Биология", "Геометрия",
    "Физическая", "Изобразительное", "Вероятность", "статистика", "искусство",
    "Предпрофильный", "программирования", "практико-ориентированных",
}


def is_yellow(color):
    return isinstance(color, (tuple, list)) and len(color) == 3 and \
        color[0] > 0.9 and color[1] > 0.9 and color[2] < 0.2


def is_red(color):
    return isinstance(color, (tuple, list)) and len(color) == 3 and \
        color[0] > 0.8 and color[1] < 0.2 and color[2] < 0.2


# ----------------------------------------------------------------------------
# Геометрия страницы
# ----------------------------------------------------------------------------
class PageCtx:
    def __init__(self, page, number):
        self.number = number
        self.words = page.extract_words(
            extra_attrs=["non_stroking_color"], x_tolerance=1.5, y_tolerance=2)
        for w in self.words:
            w["cx"] = (w["x0"] + w["x1"]) / 2
            w["cy"] = (w["top"] + w["bottom"]) / 2
        self.yellow = [r for r in page.rects if is_yellow(r.get("non_stroking_color"))]
        self.vl, self.hl = [], []
        for l in page.lines:
            self._add_line(l["x0"], l["x1"], l["top"], l["bottom"])
        for r in page.rects:   # тонкие прямоугольники тоже могут быть границами
            self._add_line(r["x0"], r["x1"], r["top"], r["bottom"], thin_only=True)
        self.text = page.extract_text() or ""

        if not self.vl:
            self.ext_top = self.ext_bot = 0
            self.col_xs = []
            self.bands = []
            return
        self.ext_top = min(v[1] for v in self.vl)
        self.ext_bot = max(v[2] for v in self.vl)
        span = self.ext_bot - self.ext_top
        raw = sorted(v[0] for v in self.vl if v[2] - v[1] >= 0.7 * span)
        full = []
        for x in raw:                      # склеиваем двойные линии (разница < 3 пт)
            if not full or x - full[-1] > 3:
                full.append(x)
        self.col_xs = full
        ys = sorted({round(h[0], 0) for h in self.hl})
        if ys and ys[0] - self.ext_top > 12:
            ys.insert(0, self.ext_top)
        if ys and self.ext_bot - ys[-1] > 12:
            ys.append(self.ext_bot)
        self.bands = [(a, b) for a, b in zip(ys, ys[1:]) if b - a > 12]

    def _add_line(self, x0, x1, top, bottom, thin_only=False):
        w, h = x1 - x0, bottom - top
        if w < 1.0 and h > 3:
            self.vl.append(((x0 + x1) / 2, top, bottom))
        elif h < 1.0 and w > 3:
            self.hl.append(((top + bottom) / 2, x0, x1))

    # границы: лева колонка «№», колонка «Время», начало области уроков
    @property
    def time_col(self):
        return (self.col_xs[1], self.col_xs[2]) if len(self.col_xs) >= 3 else None

    @property
    def lesson_left(self):
        return self.col_xs[2] if len(self.col_xs) >= 3 else None

    def words_in(self, x0, x1, y0, y1):
        return [w for w in self.words if x0 <= w["cx"] <= x1 and y0 <= w["cy"] <= y1]

    def verticals_in(self, y0, y1, min_overlap=0.5):
        res = []
        for x, t, b in self.vl:
            ov = min(b, y1) - max(t, y0)
            if ov >= min_overlap * (y1 - y0):
                res.append(x)
        return sorted(res)

    def is_yellow_at(self, x, y):
        return any(r["x0"] <= x <= r["x1"] and r["top"] <= y <= r["bottom"] for r in self.yellow)


# ----------------------------------------------------------------------------
# Разбор полосы: что это — подпись класса, строка с уроком или что-то другое
# ----------------------------------------------------------------------------
def band_kind(ctx, band):
    y0, y1 = band
    tc = ctx.time_col
    if not tc:
        return "other", None, []
    time_words = ctx.words_in(tc[0], tc[1], y0, y1)
    n = None
    for w in time_words:
        t = w["text"]
        m = TIME_START_RE.match(t)
        if m and m.group(1) in START_TO_N:
            n = START_TO_N[m.group(1)]
            break
        m = TIME_END_RE.match(t)
        if m and m.group(1) in END_TO_N:
            n = END_TO_N[m.group(1)]
    if n:
        return "data", n, []
    labels = []
    for w in ctx.words_in(ctx.lesson_left, 10_000, y0, y1):
        m = CLASS_RE.match(w["text"])
        if m and 5 <= int(m.group(1)) <= 11 and 1 <= int(m.group(2)) <= 13:
            labels.append(w)
    if labels:
        return "label", None, labels
    return "other", None, []


def parse_label_band(ctx, band, label_words):
    y0, y1 = band
    xs = ctx.verticals_in(y0, y1)
    xs = sorted({round(x, 1) for x in xs})
    out = []
    for w in sorted(label_words, key=lambda w: w["cx"]):
        left = max((x for x in xs if x <= w["cx"]), default=None)
        right = min((x for x in xs if x >= w["cx"]), default=None)
        if left is None or right is None or left == right:
            continue
        cls = w["text"].rstrip(".")
        out.append({"cls": cls, "x0": left, "x1": right})
    return out


def read_blocks(pdf_path_or_file):
    """Читает все страницы как ленту и возвращает список блоков (подпись классов + строки)."""
    pdf = pdfplumber.open(pdf_path_or_file)
    blocks, cur = [], None
    weekday = None
    pages = []
    for i, page in enumerate(pdf.pages):
        ctx = PageCtx(page, i)
        pages.append(ctx)
        if weekday is None:
            m = re.search(r"Расписание занятий\s+(\S+)", ctx.text)
            if m:
                weekday = m.group(1).lower()
        for band in ctx.bands:
            kind, n, label_words = band_kind(ctx, band)
            if kind == "label":
                labels = parse_label_band(ctx, band, label_words)
                if labels:
                    cur = {"labels": labels, "label_ctx": ctx, "rows": []}
                    blocks.append(cur)
            elif kind == "data" and cur is not None:
                cur["rows"].append({"n": n, "ctx": ctx, "y0": band[0], "y1": band[1]})
    return blocks, weekday


# ----------------------------------------------------------------------------
# Колонки класса на странице с данными
# ----------------------------------------------------------------------------
def class_span_in(ctx_rows, label, label_ctx, label_frame, rows_on_page):
    """Переводит границы класса из системы координат страницы с подписью в систему страницы с данными."""
    if label_ctx is ctx_rows:
        return label["x0"], label["x1"]
    Lb, Rb = label_frame
    y0 = min(r["y0"] for r in rows_on_page)
    y1 = max(r["y1"] for r in rows_on_page)
    xs = ctx_rows.verticals_in(y0, y1, min_overlap=0.3)
    Ld, Rd = ctx_rows.lesson_left, max(xs)
    f0 = (label["x0"] - Lb) / (Rb - Lb)
    f1 = (label["x1"] - Lb) / (Rb - Lb)
    a, b = Ld + f0 * (Rd - Ld), Ld + f1 * (Rd - Ld)
    snap = lambda v: min(xs, key=lambda x: abs(x - v)) if min(abs(x - v) for x in xs) < 15 else v
    return snap(a), snap(b)


# ----------------------------------------------------------------------------
# Разбор содержимого ячейки
# ----------------------------------------------------------------------------
def stitch_subject(lines):
    tokens = []
    for li, line in enumerate(lines):
        for ti, tok in enumerate(line):
            if ti == 0 and li > 0 and tokens and (tokens[-1] + tok) in KNOWN_WORDS:
                tokens[-1] = tokens[-1] + tok
            else:
                tokens.append(tok)
    return " ".join(tokens)


def parse_cell(ctx, x0, x1, y0, y1):
    words = ctx.words_in(x0, x1, y0, y1)
    if not words:
        return None
    words = sorted(words, key=lambda w: (round(w["top"] / 3), w["x0"]))

    # строки по вертикали
    lines = []
    for w in words:
        if lines and abs(lines[-1][0]["top"] - w["top"]) <= 3:
            lines[-1].append(w)
        else:
            lines.append([w])

    teacher_lines, rest = [], []
    for line in lines:
        if any(INITIALS_RE.match(w["text"]) for w in line):
            teacher_lines.append(line)
        else:
            rest.append(line)

    room, room_red = None, False
    subj_lines = []
    for line in rest:
        subj = []
        for w in line:
            if ROOM_RE.match(w["text"]) or w["text"] in ROOM_WORDS:
                room, room_red = w["text"].rstrip("."), is_red(w["non_stroking_color"])
            else:
                subj.append(w)
        if subj:
            subj_lines.append(subj)

    subject = stitch_subject([[w["text"] for w in l] for l in subj_lines])
    teacher = " ".join(w["text"] for l in teacher_lines for w in l)
    if subject.strip().lower() == "нет урока":
        return {"none": True}
    if not subject and not teacher:
        return None
    any_red = any(is_red(w["non_stroking_color"]) for l in subj_lines + teacher_lines for w in l)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return {
        "subject": subject,
        "room": room,
        "teacher": teacher or None,
        "changed": bool(ctx.is_yellow_at(cx, cy) or any_red),
        "room_changed": bool(room_red),
    }


def cells_for_row(ctx, x0, x1, y0, y1):
    """Делит область класса на ячейки по внутренним вертикальным границам строки."""
    h = y1 - y0
    inner = []
    for x, t, b in ctx.vl:
        if x0 + 8 < x < x1 - 8 and min(b, y1) - max(t, y0) >= 0.8 * h:
            inner.append(x)
    cuts = [x0]
    for x in sorted(inner):           # двойные линии границ (< 3 пт) считаем одной
        if x - cuts[-1] > 3:
            cuts.append(x)
    cuts.append(x1)
    return [(a, b) for a, b in zip(cuts, cuts[1:])]


def extract_class(blocks, cls, group=None):
    target = None
    for b in blocks:
        for i, lab in enumerate(b["labels"]):
            if lab["cls"] == cls:
                target = (b, lab)
    if not target:
        return None
    block, label = target
    Lb = min(l["x0"] for l in block["labels"])
    Rb = max(l["x1"] for l in block["labels"])

    by_page = {}
    for r in block["rows"]:
        by_page.setdefault(r["ctx"].number, []).append(r)

    cands = {}
    for pno, rows in by_page.items():
        ctx = rows[0]["ctx"]
        xa, xb = class_span_in(ctx, label, block["label_ctx"], (Lb, Rb), rows)
        for r in rows:
            cells = cells_for_row(ctx, xa, xb, r["y0"], r["y1"])
            if len(cells) == 1:
                cell = cells[0]
            elif group is None or group - 1 >= len(cells):
                continue
            else:
                cell = cells[group - 1]
            parsed = parse_cell(ctx, cell[0], cell[1], r["y0"], r["y1"])
            cands.setdefault(r["n"], []).append((r["y1"] - r["y0"], parsed))

    lessons = []
    for n in sorted(cands):
        parts = [p for h, p in sorted(cands[n], key=lambda t: -t[0]) if p]
        if not parts or parts[0].get("none"):
            continue
        base = dict(parts[0])
        for other in parts[1:]:        # строка могла быть разрезана границей страницы
            if other.get("none"):
                continue
            for k in ("subject", "room", "teacher"):
                if not base.get(k) and other.get(k):
                    base[k] = other[k]
            base["changed"] = base["changed"] or other["changed"]
            base["room_changed"] = base["room_changed"] or other["room_changed"]
        if not base.get("subject"):
            continue
        lessons.append({"n": n, "start": BELLS[n - 1][0], "end": BELLS[n - 1][1], **base})
    return lessons


# ----------------------------------------------------------------------------
# Скачивание: ищем на странице школы ссылку «Замена в расписании на ДД.ММ.ГГГГ (Березовая 1)»
# ----------------------------------------------------------------------------
class LinkCollector(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text, self._after = [], None, [], None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._flush_after()
            self._href, self._text = dict(attrs).get("href"), []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)
        elif self._after is not None:
            self._after["after"] += data

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self._after = {"href": self._href, "text": "".join(self._text).strip(), "after": ""}
            self.links.append(self._after)
            self._href = None

    def _flush_after(self):
        self._after = None


def find_replacement_links(page_html):
    p = LinkCollector()
    p.feed(page_html)
    found = []
    for l in p.links:
        m = re.search(r"Замена.*?(\d{1,2})\.(\d{1,2})\.(\d{4})", l["text"])
        if m and l["href"] and l["href"].lower().endswith(".pdf"):
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            found.append((d, l["href"], l["after"][:60]))
    return found


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 schedule-widget"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def fetch_latest_pdf():
    page_html = http_get(SCHEDULE_PAGE).decode("utf-8", "replace")
    links = find_replacement_links(page_html)
    mine = [x for x in links if BUILDING_HINT in x[2]] or links
    if not mine:
        raise RuntimeError("на странице расписания не найдена ссылка «Замена в расписании»")
    d, href, _ = max(mine, key=lambda x: x[0])
    url = urllib.request.urljoin(SCHEDULE_PAGE, href)
    return d, url, http_get(url)


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf", nargs="?")
    ap.add_argument("--cls", default="11.1")
    ap.add_argument("--group", type=int, default=2)
    ap.add_argument("--date", help="ГГГГ-ММ-ДД (если не скачиваем)")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("-o", "--out", default="schedule.json")
    a = ap.parse_args()

    src = None
    if a.fetch:
        d, src, data = fetch_latest_pdf()
        pdf_file, day = io.BytesIO(data), d
    else:
        pdf_file = a.pdf
        day = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else None

    blocks, weekday = read_blocks(pdf_file)
    if a.list:
        for b in blocks:
            print([l["cls"] for l in b["labels"]], "rows:", len(b["rows"]))
        return

    lessons = extract_class(blocks, a.cls, a.group)
    if lessons is None:
        sys.exit(f"класс {a.cls} не найден в файле")
    result = {
        "date": day.isoformat() if day else None,
        "weekday": weekday,
        "class": a.cls,
        "group": a.group,
        "source": src,
        "lessons": lessons,
    }
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
