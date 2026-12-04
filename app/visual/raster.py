"""Воронки та читабельність на растрових зображеннях (OpenCV + OCR)."""

from __future__ import annotations

import io
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol

import cv2
import numpy as np

from app.visual.layout import (
    Box,
    FunnelAnalysis,
    Token,
    analyze_stages,
    classify_token,
    find_chains,
    group_rows,
    row_value,
)

MIN_IMAGE_SIDE = 120
TARGET_OCR_WIDTH = 1400
REGION_OCR_WORKERS = 4
MAX_MISSED_BLOCKS = 3
# Блок, вужчий за стільки своїх висот: число може займати всю його ширину
NARROW_BLOCK_RATIO = 2.6


@dataclass
class PreparedImage:
    image: np.ndarray
    scale: float  # у скільки разів збільшено для OCR


def decode_image(data: bytes) -> np.ndarray | None:
    """Декодує зображення в BGR; прозорий фон замінюється білим."""
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as pil:
                img = cv2.cvtColor(np.array(pil.convert("RGBA")), cv2.COLOR_RGBA2BGRA)
        except Exception:
            return None
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        alpha = img[:, :, 3:4].astype(np.float32) / 255.0
        rgb = img[:, :, :3].astype(np.float32)
        return (rgb * alpha + 255.0 * (1 - alpha)).astype(np.uint8)
    return img


def prepare_for_ocr(img: np.ndarray) -> PreparedImage | None:
    h, w = img.shape[:2]
    if min(h, w) < MIN_IMAGE_SIDE:
        return None
    scale = 1.0
    if w < TARGET_OCR_WIDTH:
        scale = min(3.0, TARGET_OCR_WIDTH / w)
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return PreparedImage(image=img, scale=scale)


def _ink_mask(img: np.ndarray) -> np.ndarray:
    """Усе, що не тло: заливка блоків, текст, рамки."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    saturation = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[:, :, 1]
    return ((gray < 200) | (saturation > 50)).astype(np.uint8) * 255


def _opening_size(img: np.ndarray) -> int:
    return max(5, round(min(img.shape[:2]) * 0.015))


def _solid_mask(img: np.ndarray) -> np.ndarray:
    """Лише суцільні фігури: текст і рамки тонші за ядро зникають."""
    k = _opening_size(img)
    return cv2.morphologyEx(_ink_mask(img), cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))


def detect_blocks(img: np.ndarray) -> list[Box]:
    """Суцільні зафарбовані фігури (блоки воронки), відсортовані зверху вниз."""
    h, w = img.shape[:2]
    mask = _solid_mask(img)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes: list[Box] = []
    for contour in contours:
        x, y, bw, bh = cv2.boundingRect(contour)
        if bw < 0.08 * w or bh < 0.025 * h or bw * bh > 0.9 * w * h:
            continue
        if cv2.contourArea(contour) < 0.004 * w * h:
            continue
        boxes.append(Box(x, y, x + bw, y + bh))
    return sorted(boxes, key=lambda b: b.y1)


# ------------------------------------------------------------ вістря й кілька воронок на одній картинці


def _split_merged_tip(chain: list[Box]) -> list[Box]:
    """Велике число у вістрі перекриває проміжок, і вістря зливається з блоком над ним: останній «блок» помітно
    вищий за решту, хоча всі вони однакові. Ріжемо його там, де мав бути проміжок."""
    if len(chain) < 4 or chain[-1].width >= chain[0].width:
        return chain
    *others, last = chain
    heights = [b.height for b in others]
    step = (others[-1].y1 - others[0].y1) / (len(others) - 1)
    if max(heights) > 1.15 * min(heights) or not 1.35 * max(heights) <= last.height <= 2.2 * max(heights):
        return chain
    cut = last.y1 + step
    inset = (others[-2].width - others[-1].width) / 2
    upper = Box(last.x1, last.y1, last.x2, last.y1 + heights[-1])
    return [*others, upper, Box(last.x1 + inset, cut, last.x2 - inset, last.y2)]


def _with_tip(img: np.ndarray, chain: list[Box]) -> list[Box]:
    """Додає вузьке вістря, яке detect_blocks відкидає за розміром. Без нього передостанній блок вважався б
    вістрям, і його число обрізалося б («3850» → «385»)."""
    narrowing = chain[-1].width < chain[0].width
    last = chain[-1] if narrowing else chain[0]
    h, w = img.shape[:2]
    window = int(1.6 * last.height)
    if narrowing:
        top, bottom = int(last.y2), min(h, int(last.y2) + window)
    else:
        top, bottom = max(0, int(last.y1) - window), int(last.y1)
    left, right = max(0, int(last.x1)), min(w, int(last.x2))
    if bottom - top < 0.4 * last.height or right - left < 5:
        return chain

    # Вістря залито так само, як сусідній блок: за кольором відрізняємо його від підписів під воронкою
    block = img[int(last.y1) : int(last.y2), left:right]
    fill = np.median(block.reshape(-1, 3), axis=0)
    area = img[top:bottom, left:right]
    same = np.abs(area.astype(np.int16) - fill).max(axis=2) <= 40
    filled_rows = top + np.flatnonzero(same.sum(axis=1) >= 2)
    # Темне число у вістрі розрізає заливку на шматки — рахуємо його частиною блоку
    same |= cv2.cvtColor(area, cv2.COLOR_BGR2GRAY) < 0.55 * float(fill.mean())
    # Лише по горизонталі: по вертикалі закрився б і проміжок між блоками
    bridge = max(3, int(0.06 * last.height))
    same = cv2.morphologyEx(same.astype(np.uint8) * 255, cv2.MORPH_CLOSE, np.ones((1, bridge), np.uint8))
    k = max(3, _opening_size(img) // 4)
    same = cv2.morphologyEx(same, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    contours, _ = cv2.findContours(same, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:1]:
        x, y, bw, bh = cv2.boundingRect(contour)
        tip = Box(left + x, top + y, left + x + bw, top + y + bh)
        # Під числом вістря вже зовсім вузьке, і morphology його зрізає — доводимо до кінця заливки
        reach = 1.15 * last.height
        if narrowing:
            tip = Box(tip.x1, tip.y1, tip.x2, max([tip.y2, *(r + 1 for r in filled_rows if r < tip.y1 + reach)]))
        else:
            tip = Box(tip.x1, min([tip.y1, *(r for r in filled_rows if r > tip.y2 - reach)]), tip.x2, tip.y2)
        gap = tip.y1 - last.y2 if narrowing else last.y1 - tip.y2
        if (
            0.15 * last.width <= tip.width <= 1.02 * last.width
            and tip.height >= 0.4 * last.height
            and gap <= 0.25 * last.height
            and abs(tip.cx - last.cx) <= 0.12 * last.width
            and cv2.contourArea(contour) >= 0.3 * bw * bh
        ):
            return [*chain, tip] if narrowing else [tip, *chain]
    return chain


def _complete(img: np.ndarray, chain: list[Box]) -> list[Box]:
    """На широкій картинці за розміром відкидається не лише вістря, а й блок перед ним — шукаємо їх по черзі."""
    chain = _split_merged_tip(chain)
    for _ in range(MAX_MISSED_BLOCKS):
        longer = _split_merged_tip(_with_tip(img, chain))
        if len(longer) == len(chain):
            break
        chain = longer
    return chain


def find_image_funnels(img: np.ndarray) -> list[tuple[np.ndarray, list[Box]]]:
    """Воронки на зображенні: (картинка, блоки). Якщо їх кілька поруч (точка А і точка Б), кожна отримує власну
    копію, де написи сусідніх стерто: інакше за конверсію приймається число з воронки, що стоїть лівіше."""
    blocks = detect_blocks(img)
    chains = find_chains(blocks)
    # Коротка воронка без вістря — лише два блоки: беремо її, якщо вістря знайшлося
    rest = [b for b in blocks if not any(b in chain for chain in chains)]
    chains += find_chains(rest, min_len=2)
    chains = [chain for chain in (_complete(img, chain) for chain in chains) if len(chain) >= 3]
    if len(chains) < 2:
        return [(img, chain) for chain in chains]
    chains.sort(key=lambda c: (min(b.x1 for b in c), c[0].y1))
    return [_isolate(img, chains, idx) for idx in range(len(chains))]


def _isolate(img: np.ndarray, chains: list[list[Box]], own: int) -> tuple[np.ndarray, list[Box]]:
    """Стирає все, що належить іншим воронкам. Напис належить тій воронці, якої торкається (рамка впритул до
    блоку) або до якої ближче."""
    h, w = img.shape[:2]
    # Горизонтальне «склеювання» збирає слова напису в одну фігуру, але не з'єднує написи сусідніх воронок
    glued = cv2.dilate(_ink_mask(img), np.ones((3, max(3, round(0.005 * w))), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(glued, connectivity=8)
    owner = np.full(count, -1)
    for idx, chain in enumerate(chains):
        for b in chain:
            found = labels[int(b.cy), int(b.x1 + 0.1 * b.width) : int(b.x2 - 0.1 * b.width)]
            for label in np.unique(found[found > 0]):
                if owner[label] not in (-1, idx):
                    return img, chains[own]  # воронки з'єднані між собою — розділити написи неможливо
                owner[label] = idx
    for label in range(1, count):
        if owner[label] == -1:
            x, y, bw, bh = stats[label, :4]
            box = Box(x, y, x + bw, y + bh)
            owner[label] = min(range(len(chains)), key=lambda idx: _distance(box, chains[idx]))
    owner[0] = own
    result = img.copy()
    result[owner[labels] != own] = 255
    return result, chains[own]


def _distance(box: Box, chain: list[Box]) -> float:
    """Від напису до воронки: по горизонталі — до краю блоку на тій самій висоті."""
    block = min(chain, key=lambda b: max(b.y1 - box.cy, box.cy - b.y2, 0))
    dx = max(block.x1 - box.x2, box.x1 - block.x2, 0)
    dy = max(block.y1 - box.cy, box.cy - block.y2, 0)
    return dx + dy


def _without_blocks(img: np.ndarray, chain: list[Box]) -> np.ndarray:
    """Стирає блоки воронки: конверсія стоїть впритул до скошеного краю й заходить за верхній кут блоку."""
    result = img.copy()
    ink, solid = _ink_mask(img) > 0, _solid_mask(img) > 0
    limit = 2 * _opening_size(img)  # скоси, які зрізало _solid_mask
    h, w = ink.shape
    for b in chain:
        x1, x2 = max(0, int(b.x1) - 2), min(w, int(b.x2) + 2)
        for y in range(max(0, int(b.y1) - 2), min(h, int(b.y2) + 2)):
            filled = np.flatnonzero(solid[y, x1:x2])
            if not len(filled):
                continue
            left, right = x1 + int(filled[0]), x1 + int(filled[-1])
            stop_left, stop_right = max(0, left - limit), min(w - 1, right + limit)
            while left > stop_left and ink[y, left - 1]:
                left -= 1
            while right < stop_right and ink[y, right + 1]:
                right += 1
            result[y, max(0, left - 2) : right + 3] = 255
    return result


# ----------------------------------------------------------- OCR по регіонах
#
# Заміри на реальних воронках-зображеннях (8 воронок, 51 значення, 21 конверсія):
# OCR усього зображення (psm 11) читав 6/51 значень; збільшення ×2, сірий чи Otsu для всього кадру
# результат не покращували, а погіршували. Розпізнавання окремих фрагментів — вміст кожного блоку,
# опис праворуч, конверсія ліворуч на межі блоків — читає майже все. Otsu допомагає лише всередині
# фрагмента з білим текстом на кольорі, тому застосовується тільки коли оригінал не дав чистого числа.

_CLEAN_NUMBER_RE = re.compile(r"^(?:0|[1-9]\d{0,2}(?:[ .,]\d{3})+|[1-9]\d*)$")
_LABEL_WORD_RE = re.compile(r"[\w«»()'’+/-]{3,}")
_PERCENT_TEXT_RE = re.compile(r"\d")


class RegionReader(Protocol):
    def read_region(self, image: np.ndarray, single_line: bool, digits: bool = False) -> str: ...


def _binarize(crop: np.ndarray) -> np.ndarray:
    """Текст — чорний на білому (білі цифри на синьому блоці інвертуються)."""
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if (th == 255).mean() < 0.5:
        th = 255 - th
    return cv2.copyMakeBorder(th, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)


def _without_frames(crop: np.ndarray, whole: bool = False) -> np.ndarray:
    """Прибирає рамки текстових полів (довгі горизонтальні й вертикальні лінії) — вони збивають OCR.
    whole — лише лінії майже на весь фрагмент: коли цифри займають його цілком, коротші лінії — це їхні штрихи."""
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    _, inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    h, w = gray.shape
    h_line, v_line = (int(0.7 * w), int(0.7 * h)) if whole else (w // 8, h // 3)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, h_line), 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(25, v_line)))
    lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, h_kernel) | cv2.morphologyEx(inv, cv2.MORPH_OPEN, v_kernel)
    gray[cv2.dilate(lines, np.ones((3, 3), np.uint8)) > 0] = 255
    return cv2.copyMakeBorder(gray, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)


def _read_value(reader: RegionReader, crop: np.ndarray) -> str | None:
    attempts = (
        lambda: reader.read_region(crop, single_line=True),
        lambda: reader.read_region(_binarize(crop), single_line=True),
        lambda: reader.read_region(_binarize(crop), single_line=True, digits=True),
    )
    for attempt in attempts:
        text = attempt().strip(" |.,")
        if _CLEAN_NUMBER_RE.match(text):
            return text
    return None


# Висоти рядка, за яких Tesseract найнадійніше читає «%» (перевірено на 13 конверсіях двох реальних воронок)
LINE_HEIGHTS = (32, 24, 40)
_CLEAN_PERCENT_RE = re.compile(r"^\d{1,3}(?:[.,]\d{1,3})?%$")


def _nearest_line(clean: np.ndarray) -> np.ndarray | None:
    """Напис, найближчий до воронки (крайній праворуч) приблизно на межі блоків, без порожніх полів."""
    h, w = clean.shape[:2]
    _, ink = cv2.threshold(clean, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    glued = cv2.dilate(ink, np.ones((3, max(5, h // 8)), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(glued, connectivity=8)
    lines = [
        (x, y, bw, bh)
        for x, y, bw, bh, _ in stats[1:count]
        if 8 <= bh <= 0.6 * h and bw >= 0.8 * bh and abs(y + bh / 2 - h / 2) <= 0.3 * h
    ]
    if not lines:
        return None
    x, y, bw, bh = max(lines, key=lambda line: line[0] + line[2])
    return clean[max(0, y - 2) : y + bh + 2, max(0, x - 2) : min(w, x + bw + 2)]


def _read_conversion(reader: RegionReader, crop: np.ndarray) -> str:
    """Дрібний «%» Tesseract читає як цифру: «40,0%» → «40,09», «49,4%» → «49,49,». Тому вирізаємо сам напис і
    приводимо його до однакової висоти. Не вийшло — читаємо весь фрагмент: збільшений удвічі, тоді оригінальний."""
    clean = _without_frames(crop)
    line = _nearest_line(clean)
    if line is not None:
        text = _read_line(reader, _only_text(line), _CLEAN_PERCENT_RE)
        if text:
            return text
    enlarged = cv2.resize(clean, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    readings = []
    for image in (enlarged, clean):
        text = reader.read_region(image, single_line=False, digits=True).replace(" ", "")
        if "%" in text:
            return text
        readings.append(text)
    return readings[0] or readings[1]


def read_funnel_regions(img: np.ndarray, chain: list[Box], reader: RegionReader) -> list[Token]:
    """Токени воронки, прочитані по фрагментах: значення в центрі кожного блоку, опис праворуч у смузі
    блоку, конверсія ліворуч на межі сусідніх блоків. Координати — межі фрагмента."""
    sides = _without_blocks(img, chain)
    # Tesseract — окремий процес на кожен виклик, тож блоки читаємо паралельно
    with ThreadPoolExecutor(max_workers=REGION_OCR_WORKERS) as pool:
        per_block = pool.map(lambda idx: _read_block(img, sides, chain, idx, reader), range(len(chain)))
        return [token for tokens in per_block for token in tokens]


def _only_text(line: np.ndarray) -> np.ndarray:
    """Прибирає рамку, що лишилася біля напису: _without_frames бачить лише довгі лінії, а рамка навколо «8%»
    коротка, і OCR читає її разом із цифрою («8%» → «3%»)."""
    _, ink = cv2.threshold(line, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    parts = {i: tuple(int(v) for v in stats[i]) for i in range(1, count)}

    def inside(outer: int) -> int:
        x, y, w, h, _ = parts[outer]
        return sum(
            1
            for i, (px, py, pw, ph, _) in parts.items()
            if i != outer and px >= x and py >= y and px + pw <= x + w and py + ph <= y + h
        )

    frames = [i for i, (_, _, w, h, area) in parts.items() if area < 0.35 * w * h and inside(i) >= 2]
    frames = [i for i in frames if parts[i][2] >= 0.6 * line.shape[1] or parts[i][3] >= 0.8 * line.shape[0]]
    rest = [i for i in parts if i not in frames]
    # Бічні лінії рамки: тонкі й помітно вищі за цифри
    digits = [parts[i][3] for i in rest if parts[i][2] > 0.15 * parts[i][3]]
    if digits:
        tallest = max(digits)
        rest = [i for i in rest if not (parts[i][2] <= 0.15 * parts[i][3] and parts[i][3] > 1.15 * tallest)]
        # Залишки ліній скраю: крапка між цифрами лишається, а точка чи риска за написом — ні
        big = [i for i in rest if parts[i][3] >= 0.25 * tallest]  # кружечок «%» — близько 0,4 висоти цифри
        if big:
            left = min(parts[i][0] for i in big)
            right = max(parts[i][0] + parts[i][2] for i in big)
            rest = [i for i in rest if parts[i][0] >= left and parts[i][0] + parts[i][2] <= right]
    if not rest or len(rest) == len(parts):
        return line
    result = np.where(np.isin(labels, rest), line, 255).astype(np.uint8)
    # Пікселі згладжування навколо цифр теж потрібні: відновлюємо їх, розширивши маску на 1 px
    near = cv2.dilate(np.isin(labels, rest).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    result[near] = line[near]
    ys, xs = np.where(near)
    return result[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]


def _read_line(reader: RegionReader, line: np.ndarray, pattern: re.Pattern[str]) -> str | None:
    """Читає рядок у кількох розмірах і бере те, на чому зійшлися два читання."""
    readings: list[str] = []
    for height in LINE_HEIGHTS:
        text = reader.read_region(_to_height(line, height), single_line=True, digits=True)
        text = text.replace(" ", "").strip("|.,")
        if not pattern.match(text):
            continue
        if text in readings:
            return text
        readings.append(text)
    return readings[0] if readings else None


def _read_narrow_value(reader: RegionReader, crop: np.ndarray) -> str | None:
    """Число у вузькому блоці займає всю його ширину, а у вістрі заходить і на біле тло, тож вирізка по центру
    обрізає цифри. Беремо блок цілком і відокремлюємо цифри від заливки й тла за яскравістю."""
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).astype(np.float32)
    colored = gray[gray < 235]
    if not len(colored):
        return None
    fill = float(np.median(colored))
    dark = gray < 0.55 * fill
    # Світлі цифри — усередині заливки; біле тло навколо блоку торкається краю вирізки
    light = (gray > fill + 0.6 * (255 - fill)).astype(np.uint8)
    count, labels = cv2.connectedComponents(light, connectivity=4)
    border = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    light = (labels > 0) & ~np.isin(labels, border)
    digits = dark if dark.mean() >= light.mean() else light
    if digits.mean() < 0.005:
        return None

    text = np.where(digits, 0, 255).astype(np.uint8)
    text = _without_frames(cv2.cvtColor(text, cv2.COLOR_GRAY2BGR), whole=True)
    line = _central_line(text)
    if line is None:
        return None
    return _read_line(reader, _only_text(line), _CLEAN_NUMBER_RE)


def _central_line(text: np.ndarray) -> np.ndarray | None:
    """Рядок, найближчий до осі блоку: рамка опису чи сам опис поруч із вістрям — не число кроку."""
    h, w = text.shape[:2]
    glued = cv2.dilate(255 - text, np.ones((3, max(5, h // 8)), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(glued, connectivity=8)
    lines = [(x, y, bw, bh) for x, y, bw, bh, _ in stats[1:count] if bh >= 8 and bh >= 0.1 * h]
    if not lines:
        return None
    x, y, bw, bh = min(lines, key=lambda line: abs(line[0] + line[2] / 2 - w / 2))
    return text[max(0, y - 2) : y + bh + 2, max(0, x - 2) : min(w, x + bw + 2)]


def _to_height(line: np.ndarray, height: int) -> np.ndarray:
    scale = height / line.shape[0]
    method = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    resized = cv2.resize(line, None, fx=scale, fy=scale, interpolation=method)
    return cv2.copyMakeBorder(resized, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)


def _read_block(
    img: np.ndarray, sides: np.ndarray, chain: list[Box], idx: int, reader: RegionReader
) -> list[Token]:
    """sides — те саме зображення без блоків: з нього читаємо конверсії."""
    h, w = img.shape[:2]
    tokens: list[Token] = []
    block = chain[idx]

    def token(text: str, left: float, right: float, center_y: float) -> Token:
        # Компактна висота «рядка» в центрі фрагмента: великі рамки фрагментів злипалися б по вертикалі
        half_h = max(5, min(int((block.y2 - block.y1) * 0.15), 30))
        return Token(text, left, center_y - half_h, right, center_y + half_h, 1.0)

    x1, y1, x2, y2 = (int(v) for v in (block.x1, block.y1, block.x2, block.y2))
    cx, bh = (x1 + x2) // 2, y2 - y1
    half = max(int(0.25 * (x2 - x1)), 15)
    cy1, cy2 = y1 + bh // 12, y2 - bh // 12
    value = None
    if x2 - x1 < NARROW_BLOCK_RATIO * bh:
        value = _read_narrow_value(reader, img[y1:y2, max(0, x1 - bh // 8) : min(w, x2 + bh // 8)])
    if idx == len(chain) - 1 and len(chain) > 1 and (x2 - x1) < 0.75 * chain[idx - 1].width:
        # Нижній блок — трикутник: цифра у верхній частині, а скошені краї потрапляють у кадр
        half = max(int(0.17 * (x2 - x1)), 12)
        cy2 = y1 + int(bh * 0.7)
    value = value or _read_value(reader, img[cy1:cy2, max(0, cx - half) : cx + half])
    if value:
        tokens.append(token(value, cx - half, cx + half, (cy1 + cy2) / 2))

    if x2 + 4 < w:
        text = reader.read_region(_without_frames(img[y1:y2, x2 + 2 : w]), single_line=False)
        label = " ".join(_LABEL_WORD_RE.findall(text))
        if label:
            tokens.append(token(label, x2 + 2, w, (y1 + y2) / 2))

    if idx + 1 < len(chain):
        nxt = chain[idx + 1]
        boundary = (y2 + int(nxt.y1)) // 2
        left_edge = min(x1, int(nxt.x1)) - 2
        # Скошений край на межі блоків — там, де починається вужчий з них; самі блоки на sides стерто
        crop_edge = max(x1, int(nxt.x1)) - 2
        if left_edge > 10:
            top, bottom = max(0, boundary - bh // 2), min(h, boundary + bh // 2)
            text = _read_conversion(reader, sides[top:bottom, 0:crop_edge])
            if _PERCENT_TEXT_RE.search(text):
                # Ліворуч між блоками — конверсія; якщо OCR загубив «%», повертаємо його.
                # Для першого переходу число без % може бути частотою показів — лишаємо як є.
                if "%" not in text and idx > 0:
                    text += "%"
                tokens.append(token(text, 0, left_edge, boundary))
    return tokens


def read_image_funnels(img: np.ndarray, ocr, min_confidence: float = 0.3) -> list[FunnelAnalysis]:
    """Воронки на зображенні (зліва направо): якщо знайдено блоки — читаємо по фрагментах, інакше OCR усього
    зображення."""
    funnels = find_image_funnels(img) if hasattr(ocr, "read_region") else []
    if not funnels:
        return [analyze_image_funnel(img, ocr.read(img), min_confidence)]
    result = []
    for own, chain in funnels:
        analysis = analyze_stages(chain, [classify_token(t) for t in read_funnel_regions(own, chain, ocr)])
        analysis.source = "raster"
        if not any(s.value is not None or s.label for s in analysis.stages):
            analysis.unreadable = True
            analysis.blank = blocks_are_blank(own, chain)
        result.append(analysis)
    return result


def blocks_are_blank(img: np.ndarray, chain: list[Box]) -> bool:
    """Блоки суцільно залиті, без жодного напису: «порожня» воронка-шаблон (цифр у центрі немає)."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    # Нижній блок-трикутник не беремо: у виріз потрапляють його скошені краї
    for block in chain[:-1] if len(chain) > 2 else chain:
        x1, y1, x2, y2 = (int(v) for v in (block.x1, block.y1, block.x2, block.y2))
        # Центральна частина блоку: скошені краї трапеції і межі між блоками не враховуємо
        dx, dy = (x2 - x1) // 4, (y2 - y1) // 5
        crop = gray[y1 + dy : y2 - dy, x1 + dx : x2 - dx]
        if crop.size == 0:
            continue
        if (np.abs(crop.astype(np.int16) - int(np.median(crop))) > 40).mean() > 0.003:
            return False
    return True


# Схема (воронка, оргструктура), а не скріншот: кілька окремих зафарбованих блоків, що не займають увесь кадр
DIAGRAM_MIN_BLOCKS = 8
DIAGRAM_COVER_RANGE = (0.1, 0.6)


def is_diagram(img: np.ndarray, blocks: list[Box]) -> bool:
    if find_chains(blocks):
        return True
    h, w = img.shape[:2]
    cover = sum(b.width * b.height for b in blocks) / (w * h)
    return len(blocks) >= DIAGRAM_MIN_BLOCKS and DIAGRAM_COVER_RANGE[0] <= cover <= DIAGRAM_COVER_RANGE[1]


def displayed_text_height_pt(img: np.ndarray, ocr, display_height_pt: float, min_words: int = 5) -> float | None:
    """Медіанна висота слів так, як їх видно в документі: висота на зображенні × масштаб показу.
    Студенти вставляють велику схему й зменшують її під ширину аркуша — текст стає нечитабельним."""
    if not display_height_pt:
        return None
    scale = display_height_pt / img.shape[0]
    heights = sorted(
        t.height * scale
        for t in ocr.read(img)
        if t.confidence >= 0.6 and sum(ch.isalpha() for ch in t.text) >= 3
    )
    if len(heights) < min_words:
        return None
    return heights[len(heights) // 2]


def analyze_image_funnel(img: np.ndarray, tokens: list[Token], min_confidence: float = 0.3) -> FunnelAnalysis:
    h, w = img.shape[:2]
    infos = [classify_token(t) for t in tokens if t.confidence >= min_confidence and t.text.strip()]
    chains = find_chains(detect_blocks(img))

    if chains:
        chain = max(chains, key=len)
        analysis = analyze_stages(chain, infos)
        analysis.source = "raster"
        # Форма воронки є, а прочитати нічого не вдалося — хай подивиться людина
        if not any(s.value is not None or s.label or s.inside_text for s in analysis.stages):
            analysis.unreadable = True
        return analysis

    # Блоки не розпізнано як окремі фігури (злиті, без заливки) — будуємо кроки з рядків значень
    values = [i for i in infos if i.value is not None and i.percent is None]
    if not values:
        return FunnelAnalysis()
    median_cx = float(np.median([i.token.cx for i in values]))
    central = [i for i in values if abs(i.token.cx - median_cx) <= 0.2 * w]
    rows = [r for r in group_rows(central) if row_value(r)]
    row_values = [row_value(r)[0] for r in rows]
    monotonic = len(row_values) >= 3 and all(row_values[k] >= row_values[k + 1] for k in range(len(row_values) - 1))
    if not monotonic:
        return FunnelAnalysis()
    x1 = min(i.token.x1 for i in central) - 0.03 * w
    x2 = max(i.token.x2 for i in central) + 0.03 * w
    boxes = [Box(x1, min(i.token.y1 for i in r), x2, max(i.token.y2 for i in r)) for r in rows]
    analysis = analyze_stages(boxes, infos)
    analysis.source = "raster"
    return analysis
