"""Ширина текстових полів Word «без перенесення тексту» перед рендером у LibreOffice.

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

_EMU_PER_PT = 12700
_PLACEHOLDER_EMU = 914400  # 1 дюйм — ширина, яку Word записує такому полю замість справжньої
_DEFAULT_INSET_EMU = 91440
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
    if not changed:
        return data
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
