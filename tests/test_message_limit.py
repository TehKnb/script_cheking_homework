"""Відповідь має вміщатися в одне повідомлення Telegram (4096 символів)."""

import pytest

from app.issues import as_list
from app.models import Area, CheckResult, ExtractedData, Issue, Routing, Status, WorkType
from app.services.message_limit import fit_message
from app.services.pipeline import DocumentChecker
from tests.conftest import make_settings

TELEGRAM_LIMIT = 4096


def _result(descriptions: list[str], **data: str) -> CheckResult:
    return CheckResult(
        status=Status.MANUAL_REVIEW,
        work_type=WorkType.UNKNOWN,
        routing=Routing.MANUAL_REVIEW,
        issues=[Issue(code=f"code_{n}", area=Area.FUNNEL, description=d) for n, d in enumerate(descriptions)],
        extracted_data=ExtractedData(**data),
    )


def _message(result: CheckResult) -> str:
    """Те саме повідомлення, яке складає нода Telegram у n8n."""
    d = result.extracted_data
    issues = "\n".join("• " + i.description for i in result.issues)
    return (
        f"Тип: Стратегічне питання\nУчасник: {d.student_name}\nБізнес: {d.business}\nМісто: {d.city}\n"
        f"Пакет: {d.package}{d.flow_number}\n\n⚠️ Потрібна ручна перевірка\nПричини:\n{issues}"
    )


def _size(result: CheckResult) -> int:
    return len(_message(result).encode("utf-16-le")) // 2


def _funnel(page: int, steps: int) -> str:
    line = "Воронка на стор. {} · Опрацювання і виявлення потре… → крок {}: 195 ÷ 460 × 100% = 42,4%, а вказано 60%"
    return "Невірно розрахована конверсія воронки:" + as_list([line.format(page, n) for n in range(1, steps + 1)])


def test_two_funnels_with_many_errors_fit():
    # Як у роботі, на якій упав n8n: 15 зауважень, дві воронки з помилками в кожній конверсії
    short = [f"Зауваження {n}: " + "опис помилки в оформленні воронки " * 5 for n in range(13)]
    source = _result([*short, _funnel(3, 12), _funnel(6, 12)], student_name="Іваненко Іван", business="Переклади")
    assert _size(source) > TELEGRAM_LIMIT
    fitted = fit_message(source, 4000)
    assert _size(fitted) <= TELEGRAM_LIMIT
    # Усі зауваження на місці, короткі — без змін; скорочено лише списки, і видно, скільки пунктів сховано
    assert [i.code for i in fitted.issues] == [i.code for i in source.issues]
    assert [i.description for i in fitted.issues[:13]] == short
    for issue in fitted.issues[13:]:
        lines = issue.description.split("\n")
        shown = len(lines) - 2
        assert shown >= 1 and lines[-1] == f"    ◦ … і ще {12 - shown}"
    assert fitted.status == Status.MANUAL_REVIEW and fitted.routing == Routing.MANUAL_REVIEW


def test_short_result_is_unchanged():
    source = _result(["Відсутнє місто", _funnel(3, 2)], student_name="Іваненко Іван")
    assert fit_message(source, 4000) == source
    long = _result([_funnel(1, 60)])
    assert fit_message(long, 0) == long  # 0 — без обмеження


@pytest.mark.parametrize(
    "descriptions",
    [
        ["дуже довгий опис " * 600],
        ["🔥" * 5000],
        [f"Зауваження {n} " + "текст " * 30 for n in range(80)],
        [_funnel(n, 15) for n in range(40)],
    ],
)
def test_any_result_fits(descriptions):
    fitted = fit_message(_result(descriptions, student_name="А" * 3000, business="Б" * 3000, city="В" * 900), 4000)
    assert _size(fitted) <= TELEGRAM_LIMIT
    assert fitted.issues
    if len(fitted.issues) < len(descriptions):
        hidden = len(descriptions) - len(fitted.issues)
        assert fitted.issues[-1].description.endswith(f"і ще {hidden} зауважень не вмістилося")


def test_checker_applies_limit(monkeypatch):
    checker = DocumentChecker(make_settings(message_max_chars=1000))
    source = _result([_funnel(3, 30)], student_name="Іваненко Іван")
    monkeypatch.setattr(checker, "_run", lambda data, file_name: source)
    assert _size(source) > 1000 >= _size(checker.check(b"", "x.docx"))
