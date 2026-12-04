"""Текстові поля Word перед рендером у LibreOffice: ширина полів «без перенесення» і поля біля обтікання.

Таке поле (wrap="none") Word малює рівно по тексту, а у файлі лишає умовну ширину 1 дюйм. LibreOffice бере саме
її: «0,3%» стає вдвічі ширшим і «налазить» на воронку, а «Перше повідомлення» обрізається до «Перше».
"""

from __future__ import annotations

import io
import re
import zipfile

import docx
from docx.oxml.ns import nsmap
from lxml import etree

from app.services.styles import StyleResolver

_W = f"{{{nsmap['w']}}}"
_WP = f"{{{nsmap['wp']}}}"
_A = f"{{{nsmap['a']}}}"
_WPS = "{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"

_EMU_PER_PT = 12700
_PLACEHOLDER_EMU = 914400  # 1 дюйм — ширина, яку Word записує такому полю замість справжньої
_DEFAULT_INSET_EMU = 91440
# Скільки полів мають опинитися за лівим краєм аркуша, щоб вважати їх зсунутими
_MIN_LOST_FIELDS = 3
# Ширина літер у частках кегля (Calibri і Times New Roman відрізняються від цього на кілька відсотків)
_WIDTHS = (
    (re.compile(r"[.,:;'’|!іїІЇ()\[\] ]"), 0.28),
    (re.compile(r"[%жшщюмфыЖШЩЮМФWMwm@]"), 0.78),
    (re.compile(r"[A-ZА-ЯЄҐ]"), 0.62),
)
_DEFAULT_WIDTH = 0.51


def fit_nowrap_fields(data: bytes) -> bytes:
    """Той самий .docx, де поля «без перенесення» мають ширину свого тексту. Якщо таких полів немає — без змін."""
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        if b'wrap="none"' not in source.read("word/document.xml"):
            return data
    document = docx.Document(io.BytesIO(data))
    resolver = StyleResolver(document)
    changed = False
    for anchor in document.element.body.iter(f"{_WP}anchor", f"{_WP}inline"):
        changed |= _fit(anchor, resolver)
    return _repack(data, document) if changed else data


def restore_wrapped_fields(data: bytes) -> bytes:
    """Той самий .docx, де поля біля об'єкта з обтіканням стоять там, де їх видно у Word.

    Коли рядки обтікають воронку праворуч, Word записує положення прив'язаних до них полів від початку цих рядків,
    а LibreOffice рахує його від краю сторінки: описи й конверсії «з'їжджають» ліворуч за аркуш, і воронка виглядає
    порожньою. Зсуваємо їх назад, лише якщо щонайменше три поля опинилися за краєм аркуша."""
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        if b"wrapSquare" not in source.read("word/document.xml"):
            return data
    document = docx.Document(io.BytesIO(data))
    section = document.sections[0] if len(document.sections) else None
    if section is None or section.left_margin is None:
        return data
    margin = int(section.left_margin)
    paragraphs = [
        [a for a in p.iter(f"{_WP}anchor") if not _inside(a, f"{_W}txbxContent", _MC_FALLBACK)]
        for p in document.element.body.iter(f"{_W}p")
        if not _inside(p, f"{_W}txbxContent")
    ]
    wrapped = [
        (index, anchor)
        for index, anchors in enumerate(paragraphs)
        for anchor in anchors
        if anchor.find(f"{_WP}wrapSquare") is not None and _column_offset(anchor) is not None and not _is_field(anchor)
    ]
    changed = False
    for position, (start, holder) in enumerate(wrapped):
        end = wrapped[position + 1][0] if position + 1 < len(wrapped) else len(paragraphs)
        fields = [
            (index, anchor)
            for index in range(start, end)
            for anchor in paragraphs[index]
            if _is_field(anchor) and _column_offset(anchor) is not None
        ]
        lost = [i for i, a in fields if margin + int(_column_offset(a).text) + _width(a) <= 0]
        if len(lost) < _MIN_LOST_FIELDS:
            continue
        # Рядки поруч з об'єктом закінчуються останнім полем, що виходить за лівий край
        last = max(i for i, a in fields if margin + int(_column_offset(a).text) < 0)
        shift = int(_column_offset(holder).text) + _width(holder) + int(holder.get("distR") or 0)
        for index, anchor in fields:
            if index <= last:
                offset = _column_offset(anchor)
                offset.text = str(int(offset.text) + shift)
        changed = True
    return _repack(data, document) if changed else data


def _is_field(anchor: etree._Element) -> bool:
    return len(list(anchor.iter(f"{_WPS}txbx"))) == 1


def _column_offset(anchor: etree._Element) -> etree._Element | None:
    position = anchor.find(f"{_WP}positionH")
    if position is None or position.get("relativeFrom") != "column":
        return None
    return position.find(f"{_WP}posOffset")


def _width(anchor: etree._Element) -> int:
    extent = anchor.find(f"{_WP}extent")
    return int(extent.get("cx")) if extent is not None else 0


def _inside(element: etree._Element, *tags: str) -> bool:
    return any(a.tag in tags for a in element.iterancestors())


def _repack(data: bytes, document) -> bytes:
    xml = etree.tostring(document.element, xml_declaration=True, encoding="UTF-8", standalone=True)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            target.writestr(item, xml if item.filename == "word/document.xml" else source.read(item.filename))
    return out.getvalue()


def _fit(anchor: etree._Element, resolver: StyleResolver) -> bool:
    extent, body = anchor.find(f"{_WP}extent"), anchor.find(f".//{_WPS}bodyPr")
    if extent is None or body is None or body.get("wrap") != "none" or body.get("vert", "horz") != "horz":
        return False
    if extent.get("cx") != str(_PLACEHOLDER_EMU):
        return False
    text = max((_paragraph_width(p, resolver) for p in anchor.iter(f"{_W}p")), default=0.0)
    if not text:
        return False
    insets = sum(int(body.get(side, _DEFAULT_INSET_EMU)) for side in ("lIns", "rIns"))
    width = str(round(text * _EMU_PER_PT) + insets)
    extent.set("cx", width)
    for ext in anchor.iterfind(f".//{_A}xfrm/{_A}ext"):
        ext.set("cx", width)
    return True


def _paragraph_width(paragraph: etree._Element, resolver: StyleResolver) -> float:
    """Ширина найдовшого рядка абзацу, pt."""
    lines = [0.0]
    for run in paragraph.iter(f"{_W}r"):
        size = resolver.size_pt(resolver.rpr_chain(run, paragraph))
        for child in run:
            if child.tag == f"{_W}t":
                lines[-1] += sum(_char_width(ch) for ch in child.text or "") * size
            elif child.tag in (f"{_W}br", f"{_W}cr"):
                lines.append(0.0)
    return max(lines)


def _char_width(ch: str) -> float:
    return next((width for pattern, width in _WIDTHS if pattern.match(ch)), _DEFAULT_WIDTH)
