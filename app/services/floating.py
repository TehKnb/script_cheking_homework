"""Де в документі стоять плаваючі текстові поля й картинки.

Координати беремо з самого файлу, а не з рендеру: поля, прив'язані до різних абзаців, LibreOffice розкладає по
вертикалі інакше, ніж Word. Надійно можна порівнювати поля, прив'язані до одного абзацу, і відстані по горизонталі.
"""

from __future__ import annotations

from dataclasses import dataclass

from docx.oxml.ns import qn

_WPS_TXBX = "{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}txbx"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_EMU_PER_PT = 12700


@dataclass(frozen=True)
class Placement:
    """Положення об'єкта (pt). x — від лівого краю аркуша, None — невідомо (вирівнювання, прив'язка до символу)."""

    paragraph: int
    x: float | None
    y: float | None  # від абзацу-якоря; порівнювати можна лише з тим самим абзацом і vertical
    width: float
    height: float
    vertical: str = ""

    @property
    def cy(self) -> float | None:
        return None if self.y is None else self.y + self.height / 2


@dataclass(frozen=True)
class TextField:
    text: str
    place: Placement


def read_text_fields(document) -> list[TextField]:
    """Плаваючі текстові поля документа. Згруповані фігури пропускаємо: у них власна система координат."""
    fields: list[TextField] = []
    for index, paragraph in enumerate(_paragraphs(document)):
        for anchor in paragraph.iter(qn("wp:anchor")):
            if _inside(anchor, _MC_FALLBACK) or _inside(anchor, qn("w:txbxContent")):
                continue
            boxes = list(anchor.iter(_WPS_TXBX))
            if len(boxes) != 1:
                continue
            text = " ".join("".join(t.text or "" for t in boxes[0].iter(qn("w:t"))).split())
            if text:
                fields.append(TextField(text, read_placement(document, anchor, index)))
    return fields


def paragraph_index(document, element) -> int | None:
    """Номер абзацу, до якого прив'язано об'єкт (у тій самій нумерації, що й у полів)."""
    for ancestor in element.iterancestors(qn("w:p")):
        for index, paragraph in enumerate(_paragraphs(document)):
            if paragraph is ancestor:
                return index
    return None


def read_placement(document, holder, paragraph: int) -> Placement:
    """holder — wp:anchor або wp:inline."""
    extent = holder.find(qn("wp:extent"))
    width, height = (int(extent.get(a)) / _EMU_PER_PT for a in ("cx", "cy")) if extent is not None else (0.0, 0.0)
    if holder.tag != qn("wp:anchor"):
        return Placement(paragraph, None, None, width, height)
    x, relative_x = _offset(holder.find(qn("wp:positionH")))
    y, relative_y = _offset(holder.find(qn("wp:positionV")))
    if x is not None and relative_x in ("column", "margin"):
        x += _left_margin(document)
    elif relative_x != "page":
        x = None
    return Placement(paragraph, x, y, width, height, relative_y)


def _paragraphs(document):
    return (p for p in document.element.body.iter(qn("w:p")) if not _inside(p, qn("w:txbxContent")))


def _offset(position) -> tuple[float | None, str]:
    if position is None:
        return None, ""
    value = position.findtext(qn("wp:posOffset"))
    return (int(value) / _EMU_PER_PT if value else None), position.get("relativeFrom") or ""


def _left_margin(document) -> float:
    margin = document.sections[0].left_margin if len(document.sections) else None
    return margin.pt if margin is not None else 0.0


def _inside(element, tag: str) -> bool:
    return any(a.tag == tag for a in element.iterancestors())
