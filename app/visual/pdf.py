"""Аналіз відрендереного PDF: векторні воронки (SmartArt, фігури) та дрібний текст.

PDF рендерить LibreOffice — так ми бачимо документ так само, як його бачить перевіряючий:
SmartArt, фігури й текстові поля з реальними координатами на сторінці.
"""

from __future__ import annotations

import io
import logging
import re
import statistics
from dataclasses import dataclass, field

from app.services.floating import TextField
from app.visual.layout import Box, FunnelAnalysis, Token, analyze_stages, classify_token, find_chains, left_edge

logger = logging.getLogger(__name__)

# Наскільки далеко від краю блоку може стояти підпис/конверсія (pt). Далі — основний текст документа
SIDE_LIMIT_PT = 90
MIN_SHAPE_WIDTH_PT = 18
MIN_SHAPE_HEIGHT_PT = 8
# Текстове поле (опис/конверсія) «налазить» на воронку, якщо перекриває блоки більше ніж на стільки pt².
# У прийнятій роботі рамка опису зачіпала кут блоку на ~19 pt² (кутик 6×6 pt) — це ще не «закриває воронку»
FIELD_OVERLAP_MIN_PT2 = 60.0
# Поля, що накривають одне одного щонайменше на таку частку, — слід невдалого рендеру, а не роботи студента
COLLAPSED_OVERLAP = 0.25
COLLAPSED_MIN_PAIRS = 2


Point = tuple[float, float]


@dataclass
class PdfPage:
    number: int
    width: float
    height: float
    shapes: list[Box]
    words: list[Token]
    frames: list[Box] = field(default_factory=list)  # рамки текстових полів (біла заливка або лише обводка)
    polygons: dict[Box, list[Point]] = field(default_factory=dict)  # точна форма зафарбованих фігур


def read_pdf(pdf_bytes: bytes) -> list[PdfPage]:
    import pdfplumber

    pages: list[PdfPage] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for number, page in enumerate(pdf.pages, start=1):
            shapes: list[Box] = []
            polygons: dict[Box, list[Point]] = {}
            frames: list[Box] = []
            for o in page.rects + page.curves:
                box = Box(o["x0"], o["top"], o["x1"], o["bottom"])
                visible = o["top"] >= -1 and o["bottom"] <= page.height + 1
                if (
                    o.get("fill")
                    and _is_colored(o.get("non_stroking_color"))
                    and box.width >= MIN_SHAPE_WIDTH_PT
                    and box.height >= MIN_SHAPE_HEIGHT_PT
                    and not (box.width > 0.9 * page.width and box.height > 0.5 * page.height)
                    # Фігури за межами аркуша не видно (плаваючі об'єкти, що «з'їхали» при рендері)
                    and visible
                ):
                    shapes.append(box)
                    polygons[box] = _polygon(o)
                elif (
                    visible
                    # Рамка поля — біла заливка або видима обводка; біла обводка блоків воронки рамкою не є
                    and (
                        (o.get("fill") and _is_white(o.get("non_stroking_color")))
                        or (o.get("stroke") and not _is_white(o.get("stroking_color")))
                    )
                    and 8 <= box.width <= 0.6 * page.width
                    and 6 <= box.height <= 0.3 * page.height
                ):
                    frames.append(box)
            words = []
            for w in page.extract_words(extra_attrs=["size", "non_stroking_color"]):
                token = Token(w["text"], w["x0"], w["top"], w["x1"], w["bottom"], 1.0, float(w.get("size") or 0))
                # Білий текст на білому аркуші не видно (службові нотатки), а на кольоровому блоці — видно
                if _is_white(w.get("non_stroking_color")) and not any(s.contains(token.cx, token.cy) for s in shapes):
                    continue
                words.append(token)
            words = _merge_percent_signs(words)
            pages.append(PdfPage(number, float(page.width), float(page.height), shapes, words, frames, polygons))
    return pages


def find_vector_funnels(
    pages: list[PdfPage],
    pyramids: list[list[str]] | None = None,
    fields_text: str = "",
    fields: list[TextField] | None = None,
) -> list[tuple[int, FunnelAnalysis]]:
    """pyramids — тексти блоків SmartArt-пірамід із файлу (уточнюють числа, прочитані з рендеру).
    fields_text — тексти полів Word, по одному в рядку: у вузькому полі «%» не вміщається, і його не видно.
    fields — ті самі поля з місцем у файлі: за ними відновлюємо порядок, коли рендер склав поля стосом."""
    percents = _hidden_percents(fields_text)
    chains = {page.number: find_chains(page.shapes) for page in pages}
    single = sum(len(found) for found in chains.values()) == 1
    found: list[tuple[int, FunnelAnalysis]] = []
    for page in pages:
        for chain in chains[page.number]:
            height = max(b.height for b in chain)
            top = chain[0].y1 - height
            bottom = chain[-1].y2 + height
            # Текст у блоках іншої схеми (оргструктура під воронкою) — не описи воронки. Чужа схема виходить
            # за межі воронки по висоті; кольорові рамки описів поруч із блоками — ні
            foreign = [
                s for s in page.shapes if s not in chain and (s.y2 > chain[-1].y2 + 2 or s.y1 < chain[0].y1 - 2)
            ]
            infos = [
                classify_token(_with_percent(w, chain, percents))
                for w in page.words
                if top <= w.cy <= bottom and not any(s.contains(w.cx, w.cy) for s in foreign)
            ]
            if fields and _fields_collapsed(page, chain):
                rebuilt = _from_file_order(chain, infos, fields) if single else None
                found.append((page.number, rebuilt or FunnelAnalysis(stages=[], is_funnel=True, unreadable=True)))
                continue
            analysis = analyze_stages(chain, infos, side_limit=SIDE_LIMIT_PT)
            for texts in pyramids or []:
                refined = analyze_stages(chain, infos, side_limit=SIDE_LIMIT_PT, known_values=texts)
                if [s.value for s in refined.stages] != [s.value for s in analysis.stages]:
                    analysis = refined
                    break
            analysis.overlapping_fields = _overlapping_fields(page, chain, analysis)
            found.append((page.number, analysis))
    return found


def _fields_collapsed(page: PdfPage, chain: list[Box]) -> bool:
    """Рядки поруч із воронкою LibreOffice розкладає інакше, ніж Word, і прив'язані до них поля складаються стосом."""
    top, bottom = chain[0].y1 - chain[0].height, chain[-1].y2 + chain[-1].height
    frames: list[Box] = []
    for f in page.frames:
        # Заливку й обводку того самого поля намальовано окремо
        if top <= f.cy <= bottom and not any(_covered(f, other) > 0.9 and _covered(other, f) > 0.9 for other in frames):
            frames.append(f)
    pairs = sum(
        1
        for i, a in enumerate(frames)
        for b in frames[i + 1 :]
        if max(_covered(a, b), _covered(b, a)) >= COLLAPSED_OVERLAP
    )
    return pairs >= COLLAPSED_MIN_PAIRS


def _covered(a: Box, b: Box) -> float:
    """Яку частку a накриває b."""
    w, h = min(a.x2, b.x2) - max(a.x1, b.x1), min(a.y2, b.y2) - max(a.y1, b.y1)
    return w * h / (a.width * a.height) if w > 0 and h > 0 and a.width and a.height else 0.0


def _from_file_order(chain: list[Box], infos: list, fields: list[TextField]) -> FunnelAnalysis | None:
    """Описи й конверсії в порядку, у якому вони йдуть у файлі. Лише коли їх рівно стільки, скільки має бути:
    опис на кожен блок і конверсія (або частота показів без «%») на кожен перехід. Розташування не оцінюємо."""
    ordered = sorted(fields, key=lambda f: (f.place.paragraph, f.place.y or 0.0))
    numbers = [f.text.replace(" ", "") for f in ordered if re.fullmatch(r"[\d\s.,]+%?", f.text)]
    labels = [f.text for f in ordered if sum(ch.isalpha() for ch in f.text) >= 3]
    if len(labels) != len(chain) or len(numbers) != len(chain) - 1:
        return None
    inside = [i for i in infos if i.letters == 0 and any(abs(i.token.cx - b.cx) <= 0.3 * b.width for b in _rows(chain, i))]
    placed = []
    for idx, (box, label) in enumerate(zip(chain, labels)):
        placed.append(Token(label, box.x2 + 5, box.cy - 4, box.x2 + 60, box.cy + 4))
        if idx < len(numbers):
            y, x = (box.y2 + chain[idx + 1].y1) / 2, min(box.x1, chain[idx + 1].x1) - 5
            placed.append(Token(numbers[idx], x - 25, y - 4, x, y + 4))
    return analyze_stages(chain, inside + [classify_token(t) for t in placed], side_limit=SIDE_LIMIT_PT)


def _rows(chain: list[Box], info) -> list[Box]:
    return [b for b in chain if b.y1 <= info.token.cy <= b.y2]


def _hidden_percents(fields_text: str) -> set[str]:
    """Числа, які в полях документа стоять лише з «%»: «100%» є, а поля «100» немає."""
    lines = {re.sub(r"\s", "", line) for line in fields_text.splitlines()}
    return {line[:-1] for line in lines if re.fullmatch(r"\d+(?:[.,]\d+)?%", line) and line[:-1] not in lines}


def _with_percent(word: Token, chain: list[Box], percents: set[str]) -> Token:
    """Повертає «%», який рендер обрізав у вузькому полі ліворуч від воронки."""
    if word.text not in percents or word.cx >= chain[0].cx:
        return word
    if any(b.contains(word.cx, word.cy) and word.cx >= left_edge(chain, i, word.cy) for i, b in enumerate(chain)):
        return word
    return Token(word.text + "%", word.x1, word.y1, word.x2, word.y2, word.confidence, word.size)


def _overlapping_fields(page: PdfPage, chain: list[Box], analysis: FunnelAnalysis) -> list[str]:
    """Описи й конверсії, чиї текстові поля заходять на блоки воронки (закривають її)."""
    fields = [(s.label, s.label_box) for s in analysis.stages if s.label_box is not None]
    fields += [(f"{c.stated:g}%", c.stated_box) for c in analysis.conversions if c.stated_box is not None]
    blocks = [page.polygons.get(b) or _rect(b) for b in chain]
    found: list[str] = []
    for text, box in fields:
        containing = [f for f in page.frames if f.contains(box.cx, box.cy)]
        region = min(containing, key=lambda f: f.width * f.height) if containing else box
        if sum(_overlap_area(_rect(region), block) for block in blocks) >= FIELD_OVERLAP_MIN_PT2:
            found.append(text)
    return found


def _polygon(obj: dict) -> list[Point]:
    pts = obj.get("pts")
    if pts and len(pts) >= 3:
        return [(float(x), float(y)) for x, y in pts]
    return _rect(Box(obj["x0"], obj["top"], obj["x1"], obj["bottom"]))


def _rect(box: Box) -> list[Point]:
    return [(box.x1, box.y1), (box.x2, box.y1), (box.x2, box.y2), (box.x1, box.y2)]


def _overlap_area(rect: list[Point], polygon: list[Point]) -> float:
    """Площа перетину прямокутника з (опуклою) фігурою: відсікання Сазерленда — Ходжмена + формула Гаусса."""
    x1, y1 = rect[0]
    x2, y2 = rect[2]
    clipped = polygon
    for inside, cross in (
        (lambda p: p[0] >= x1, lambda a, b: _at_x(a, b, x1)),
        (lambda p: p[0] <= x2, lambda a, b: _at_x(a, b, x2)),
        (lambda p: p[1] >= y1, lambda a, b: _at_y(a, b, y1)),
        (lambda p: p[1] <= y2, lambda a, b: _at_y(a, b, y2)),
    ):
        source, clipped = clipped, []
        for i, current in enumerate(source):
            previous = source[i - 1]
            if inside(current):
                if not inside(previous):
                    clipped.append(cross(previous, current))
                clipped.append(current)
            elif inside(previous):
                clipped.append(cross(previous, current))
        if not clipped:
            return 0.0
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(clipped, clipped[1:] + clipped[:1]))) / 2


def _at_x(a: Point, b: Point, x: float) -> Point:
    t = (x - a[0]) / (b[0] - a[0]) if b[0] != a[0] else 0.0
    return (x, a[1] + t * (b[1] - a[1]))


def _at_y(a: Point, b: Point, y: float) -> Point:
    t = (y - a[1]) / (b[1] - a[1]) if b[1] != a[1] else 0.0
    return (a[0] + t * (b[0] - a[0]), y)


def find_small_text(pages: list[PdfPage], body_size_pt: float = 12.0, min_words: int = 15) -> list[str]:
    """Слова, набрані помітно дрібніше за основний текст (оргструктури, таблиці, підписи SmartArt)."""
    sizes = [w.size for p in pages for w in p.words if w.size and any(ch.isalpha() for ch in w.text)]
    if not sizes:
        return []
    # Якщо весь документ відрендерився в іншому масштабі — орієнтуємося на його типовий (верхній квартиль) розмір
    upper = statistics.quantiles(sizes, n=4)[2] if len(sizes) >= 4 else max(sizes)
    reference = min(body_size_pt, upper)
    threshold = min(8.0, 0.65 * reference)
    small = [w.text for p in pages for w in p.words if w.size and w.size < threshold and any(ch.isalpha() for ch in w.text)]
    return small if len(small) >= min_words else []


def _merge_percent_signs(words: list[Token]) -> list[Token]:
    """«0,2 %» рендериться двома словами — склеюємо знак відсотка з числом. У вузькому текстовому полі Word
    переносить «%» на наступний рядок під число («140» / «%») — такий знак теж належить числу."""
    merged: list[Token] = []
    for word in words:
        target = _percent_owner(merged, word) if word.text.startswith("%") else None
        if target is None:
            merged.append(word)
            continue
        prev = merged[target]
        merged[target] = Token(
            prev.text + word.text, prev.x1, min(prev.y1, word.y1), max(prev.x2, word.x2), max(prev.y2, word.y2), 1.0, prev.size
        )
    return merged


def _percent_owner(merged: list[Token], sign: Token) -> int | None:
    """Індекс числа, до якого належить знак «%»: праворуч у тому ж рядку або над ним (перенесений рядок)."""
    for idx in range(len(merged) - 1, max(-1, len(merged) - 6), -1):
        prev = merged[idx]
        if not prev.text[-1:].isdigit():
            continue
        same_line = abs(prev.cy - sign.cy) < 3 and 0 <= sign.x1 - prev.x2 < 6
        wrapped = (
            0 <= sign.y1 - prev.y2 < 0.6 * max(prev.height, 1)
            and prev.x1 - 3 <= sign.x1 <= prev.x2
        )
        if same_line or wrapped:
            return idx
    return None


def _rgb(color) -> tuple[float, float, float] | None:
    if color is None:
        return None
    if isinstance(color, (int, float)):
        return (float(color),) * 3
    if isinstance(color, (list, tuple)):
        values = [float(v) for v in color if isinstance(v, (int, float))]
        if len(values) == 1:
            return (values[0],) * 3
        if len(values) == 3:
            return tuple(values)  # type: ignore[return-value]
        if len(values) == 4:  # CMYK
            c, m, y, k = values
            return ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    return None


def _is_white(color) -> bool:
    rgb = _rgb(color)
    return rgb is not None and min(rgb) > 0.95


def _is_colored(color) -> bool:
    """Заливка, яку видно як блок: не біла (білі — текстові поля з підписами)."""
    rgb = _rgb(color)
    return rgb is not None and min(rgb) <= 0.92
