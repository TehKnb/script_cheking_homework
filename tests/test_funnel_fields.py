"""Воронка-картинка, навколо якої описи й конверсії стоять текстовими полями Word."""

import io

import docx
import pytest
from docx.oxml import parse_xml

from app.checkers.funnel import FunnelPicture, _check_field_positions
from app.issues import IssueCollector
from app.services.document_loader import ParsedDocument
from app.services.floating import Placement, TextField, read_text_fields
from app.visual.layout import Box, Token, analyze_stages
from app.visual.pdf import PdfPage, find_vector_funnels

BLOCK = 24.0  # висота блоку в документі, pt
STEPS = ["Отримали контакт", "Виявили потреби", "Узгодили зустріч", "Провели зустріч", "Передплата"]
PERCENTS = ["80%", "83,3%", "85,7%", "90%"]


def _picture(x: float | None = 100.0) -> FunnelPicture:
    blocks = [Box(20 * i, BLOCK * i, 220 - 20 * i, BLOCK * (i + 1) - 1) for i in range(len(STEPS))]
    return FunnelPicture("Зображення 1", analyze_stages(blocks, []), Placement(10, x, 0, 220, 120), 1.0)


def _fields(shift: float, conversion_x=lambda i: 10.0 + 20 * i) -> list[TextField]:
    """Опис кроку й конверсія прив'язані до одного абзацу; shift — наскільки конверсія нижче за опис."""
    fields = []
    for i, step in enumerate(STEPS):
        fields.append(TextField(step, Placement(11 + i, 340, 10, 150, 20, "paragraph")))
        if i < len(PERCENTS):
            fields.append(TextField(PERCENTS[i], Placement(11 + i, conversion_x(i), 10 + shift, 60, 20, "paragraph")))
    return fields


def _issues(fields: list[TextField], picture: FunnelPicture | None = None) -> list[str]:
    issues = IssueCollector()
    _check_field_positions(ParsedDocument([], text_fields=fields), [picture or _picture()], issues)
    return [i.description for i in issues.issues]


def test_conversions_level_with_steps_are_misplaced():
    [text] = _issues(_fields(shift=1.2))
    assert "навпроти кроків, а не на межі між ними" in text and "«80%» навпроти «Отримали контакт»" in text


@pytest.mark.parametrize("shift", [BLOCK / 2, -BLOCK / 2, BLOCK / 2 - 4])
def test_conversions_between_steps_are_accepted(shift):
    assert _issues(_fields(shift)) == []


def test_repeated_labels_beyond_the_blocks_are_reported():
    copies = [TextField(t, Placement(11 + i, -30, 30, 74, 20, "paragraph")) for i, t in enumerate(STEPS[:2])]
    [text] = _issues(_fields(shift=BLOCK / 2) + copies)
    assert "7 описів на 5 блоків" in text and "«Отримали контакт», «Виявили потреби»" in text


def test_labels_without_copies_or_extra_fields_are_not_reported():
    other = TextField("Примітка до воронки", Placement(12, 20, 140, 120, 20, "paragraph"))
    assert _issues(_fields(shift=BLOCK / 2) + [other]) == []  # зайве поле, але не копія опису
    assert _issues(_fields(shift=BLOCK / 2)[:-2] + [_fields(shift=BLOCK / 2)[0]]) == []  # копія, але описів не більше


def test_fields_of_different_paragraphs_are_not_compared():
    """Відстань між абзацами залежить від програми, тож судити про висоту не можна."""
    fields = [
        TextField(f.text, Placement(2 * f.place.paragraph + ("%" in f.text), f.place.x, 10, 60, 20, "paragraph"))
        for f in _fields(shift=0)
    ]
    assert _issues([f for f in fields if f.place.paragraph < 45]) == []


def test_straight_column_of_conversions_is_far_at_the_bottom():
    column = _fields(BLOCK / 2, conversion_x=lambda i: 10.0)
    assert "далеко від воронки (до 90 pt)" in _issues(column)[0]
    assert _issues(column, _picture(x=None)) == []  # де стоїть картинка, невідомо


def test_few_fields_or_readable_conversions_are_skipped():
    assert _issues(_fields(shift=0)[:4]) == []
    far = [TextField(f.text, Placement(f.place.paragraph + 100, *list(vars(f.place).values())[1:])) for f in _fields(0)]
    assert _issues(far) == []


def test_text_fields_are_read_with_page_coordinates():
    document = docx.Document()
    document.add_paragraph("Текст")
    paragraph = document.add_paragraph()
    for relative, text in (("column", "80%"), ("page", "Крок"), ("character", "75%")):
        paragraph._p.append(_anchor(relative, text))
    buffer = io.BytesIO()
    document.save(buffer)
    fields = read_text_fields(docx.Document(buffer))
    margin = document.sections[0].left_margin.pt
    assert [(f.text, f.place.x) for f in fields] == [("80%", margin + 10), ("Крок", 10), ("75%", None)]
    assert all(f.place.paragraph == 1 and f.place.y == 20 and f.place.cy == 30 for f in fields)


def _anchor(relative: str, text: str):
    return parse_xml(
        '<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><w:drawing><wp:anchor>'
        f'<wp:positionH relativeFrom="{relative}"><wp:posOffset>127000</wp:posOffset></wp:positionH>'
        '<wp:positionV relativeFrom="paragraph"><wp:posOffset>254000</wp:posOffset></wp:positionV>'
        '<wp:extent cx="762000" cy="254000"/><a:graphic><a:graphicData uri=""><wps:wsp><wps:txbx><w:txbxContent>'
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:txbxContent></wps:txbx></wps:wsp></a:graphicData></a:graphic>"
        "</wp:anchor></w:drawing></w:r>"
    )


# --------------------------------------------- рендер, що склав поля стосом


def _collapsed_page() -> PdfPage:
    """Блоки й числа на місці, а поля описів і конверсій лежать одне на одному біля верху воронки."""
    blocks = [Box(100 + 20 * i, 100 + 50 * i, 340 - 20 * i, 148 + 50 * i) for i in range(4)]
    words = [Token(v, b.cx - 10, b.cy - 6, b.cx + 10, b.cy + 6) for v, b in zip(("20000", "1000", "970", "950"), blocks)]
    frames = [Box(350, 110 + 8 * i, 480, 136 + 8 * i) for i in range(4)] + [Box(20, 120 + 8 * i, 90, 146 + 8 * i) for i in range(3)]
    words += [Token("Охоплення", 360, 115, 420, 127), Token("98%", 60, 140, 85, 152)]
    return PdfPage(1, 600, 800, blocks, words, frames)


def _file_fields(percents: list[str]) -> list[TextField]:
    labels = ["Охоплення", "Прийшли", "Виявили потреби", "Купили"]
    fields = [TextField(t, Placement(2 * i, 350, 5, 130, 26, "paragraph")) for i, t in enumerate(labels)]
    return fields + [TextField(t, Placement(2 * i + 1, 20, 5, 70, 26, "paragraph")) for i, t in enumerate(percents)]


def test_collapsed_fields_are_taken_in_file_order():
    [(_, analysis)] = find_vector_funnels([_collapsed_page()], fields=_file_fields(["5%", "97%", "98%"]))
    assert [s.label for s in analysis.stages] == ["Охоплення", "Прийшли", "Виявили потреби", "Купили"]
    assert [s.value for s in analysis.stages] == [20000, 1000, 970, 950]
    assert [c.stated for c in analysis.conversions] == [5, 97, 98]
    assert analysis.misplaced_conversions == [] and analysis.overlapping_fields == []


def test_wrong_conversion_is_found_in_collapsed_fields():
    [(_, analysis)] = find_vector_funnels([_collapsed_page()], fields=_file_fields(["5%", "79%", "98%"]))
    assert [(c.stated, round(c.expected)) for c in analysis.conversions] == [(5, 5), (79, 97), (98, 98)]


def test_collapsed_fields_of_another_number_need_a_person():
    [(_, analysis)] = find_vector_funnels([_collapsed_page()], fields=_file_fields(["5%", "97%"]))
    assert analysis.unreadable


def test_separate_fields_are_read_from_the_page():
    page = _collapsed_page()
    page.frames = [Box(350, 110 + 50 * i, 480, 136 + 50 * i) for i in range(4)]
    page.frames += list(page.frames)  # заливка й обводка тих самих полів
    [(_, analysis)] = find_vector_funnels([page], fields=_file_fields(["5%", "97%", "98%"]))
    assert [s.label for s in analysis.stages] == ["Охоплення", "", "", ""]
