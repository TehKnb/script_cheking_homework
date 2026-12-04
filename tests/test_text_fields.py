"""Поля Word «без перенесення»: ширина за текстом, а не умовний 1 дюйм із файлу."""

import io
import re
import zipfile

import pytest

from app.services import converter
from app.services.text_fields import fit_nowrap_fields, restore_wrapped_fields
from tests.builders import DocSpec, build_docx, header_parts, plain
from tests.conftest import make_settings

_NS = (
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
)


def _docx(*fields: tuple[str, str, int]) -> bytes:
    """fields — (текст, wrap, ширина у файлі, EMU); шрифт 11 pt."""
    body = "".join(
        f'<w:p><w:r><w:drawing><wp:anchor {_NS}><wp:extent cx="{width}" cy="320000"/><a:graphic><wps:wsp><wps:spPr>'
        f'<a:xfrm><a:off x="0" y="0"/><a:ext cx="{width}" cy="320000"/></a:xfrm></wps:spPr><wps:txbx><w:txbxContent><w:p>'
        f'<w:r><w:rPr><w:sz w:val="22"/></w:rPr><w:t>{text}</w:t></w:r></w:p></w:txbxContent></wps:txbx>'
        f'<wps:bodyPr wrap="{wrap}" lIns="91440" rIns="91440"><a:noAutofit/></wps:bodyPr></wps:wsp></a:graphic>'
        "</wp:anchor></w:drawing></w:r></w:p>"
        for text, wrap, width in fields
    )
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(build_docx(DocSpec(header_parts(), plain("Текст."))))) as source:
        with zipfile.ZipFile(out, "w") as target:
            for item in source.infolist():
                data = source.read(item.filename)
                if item.filename == "word/document.xml":
                    data = data.replace(b"<w:body>", b"<w:body>" + body.encode("utf-8"), 1)
                target.writestr(item, data)
    return out.getvalue()


def _widths(data: bytes) -> list[tuple[float, float]]:
    xml = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode("utf-8")
    pairs = zip(re.findall(r'<wp:extent cx="(\d+)"', xml), re.findall(r'<a:ext cx="(\d+)"', xml))
    return [(int(a) / 12700, int(b) / 12700) for a, b in pairs]


def test_placeholder_width_becomes_text_width():
    data = fit_nowrap_fields(_docx(("0,3%", "none", 914400), ("Перше повідомлення", "none", 914400)))
    (percent, inner), (label, _) = _widths(data)
    assert percent == inner == pytest.approx(37, abs=2)  # у Word ≈ 36 pt, а не 72
    assert label == pytest.approx(116, abs=5)  # у Word ≈ 113 pt


def test_other_fields_keep_their_size():
    source = _docx(("48%", "square", 914400), ("100%", "none", 533400), ("", "none", 914400))
    assert fit_nowrap_fields(source) is source
    plain_doc = build_docx(DocSpec(header_parts(), plain("Текст.")))
    assert fit_nowrap_fields(plain_doc) is plain_doc


def test_render_uses_fitted_fields_and_survives_failure(monkeypatch):
    sent: list[bytes] = []
    monkeypatch.setattr(converter, "convert_document", lambda data, *a: sent.append(data) or b"%PDF")
    source = _docx(("0,3%", "none", 914400))
    converter.render_pdf(source, make_settings())
    assert _widths(sent[-1])[0][0] < 45
    converter.render_pdf(b"not a zip", make_settings())
    assert sent[-1] == b"not a zip"


def _wrapped_docx(offsets: list[int]) -> bytes:
    """Об'єкт 314 pt з обтіканням, далі абзаци з полями; offsets — зсув поля від колонки, pt."""

    def anchor(x: float, width: float, content: str, extra: str = "") -> str:
        return (
            f'<w:p><w:r><w:drawing><wp:anchor {_NS} distR="114300"><wp:positionH relativeFrom="column"><wp:posOffset>'
            f"{round(x * 12700)}</wp:posOffset></wp:positionH>"
            f'<wp:extent cx="{round(width * 12700)}" cy="320000"/>{extra}<a:graphic>{content}</a:graphic></wp:anchor></w:drawing></w:r></w:p>'
        )

    field = "<wps:wsp><wps:txbx><w:txbxContent><w:p><w:r><w:t>10%</w:t></w:r></w:p></w:txbxContent></wps:txbx></wps:wsp>"
    body = anchor(14, 314, "", '<wp:wrapSquare wrapText="bothSides"/>') + "".join(anchor(x, 42, field) for x in offsets)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(build_docx(DocSpec(header_parts(), plain("Текст."))))) as source:
        with zipfile.ZipFile(out, "w") as target:
            for item in source.infolist():
                data = source.read(item.filename)
                if item.filename == "word/document.xml":
                    data = data.replace(b"<w:body>", b"<w:body>" + body.encode("utf-8"), 1)
                target.writestr(item, data)
    return out.getvalue()


def _offsets(data: bytes) -> list[int]:
    xml = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode("utf-8")
    return [round(int(v) / 12700) for v in re.findall(r"posOffset>(-?\d+)<", xml)]


def test_fields_beside_a_wrapped_funnel_return_to_the_page():
    # 14 + 314 + 9 = 337: від початку рядків, що обтікають воронку. Останнє поле стоїть уже під нею
    assert _offsets(restore_wrapped_fields(_wrapped_docx([-361, -349, -335, -144, 20]))) == [14, -24, -12, 2, 193, 20]


def test_fields_on_the_page_are_not_moved():
    source = _wrapped_docx([-35, 30, 52, 340])
    assert restore_wrapped_fields(source) is source
