"""Обсяг відповіді під повідомлення Telegram.

n8n складає одне повідомлення з полів extracted_data і всіх описів зауважень, а Telegram не приймає понад
4096 символів («message is too long»). У роботі з кількома воронками самі лише конверсії дають більше.
"""

from __future__ import annotations

import re

from app.models import CheckResult
from app.utils.text import shorten

# Підписи полів, заголовок («Потрібна ручна перевірка. Причини:») і запас на зміну шаблону в n8n
_TEMPLATE_RESERVE = 200
_MAX_FIELD_CHARS = 200
_MIN_DESCRIPTION_CHARS = 200
_ITEM = "    ◦ "
_MORE_RE = re.compile(r"^    ◦ … і ще (\d+)$")


def fit_message(result: CheckResult, max_chars: int) -> CheckResult:
    """Скорочує описи так, щоб повідомлення вмістилося в max_chars (0 — без обмеження). Спершу коротшають
    найдовші списки («… і ще 5»), потім — найдовші описи, і лише в крайньому разі зникають останні зауваження.
    Статус і маршрут не змінюються."""
    if max_chars <= 0:
        return result
    data = result.extracted_data
    fields = {name: shorten(value, _MAX_FIELD_CHARS) for name, value in data.model_dump().items()}
    budget = max_chars - _TEMPLATE_RESERVE - sum(_length(v) for v in fields.values())
    descriptions = _fit([issue.description for issue in result.issues], budget)
    issues = [i.model_copy(update={"description": d}) for i, d in zip(result.issues, descriptions)]
    return result.model_copy(update={"issues": issues, "extracted_data": data.model_copy(update=fields)})


def _length(text: str) -> int:
    """Telegram рахує в одиницях UTF-16: емодзі — це два символи."""
    return len(text.encode("utf-16-le")) // 2


def _total(descriptions: list[str]) -> int:
    return sum(_length(d) + 3 for d in descriptions)  # «• » і перенос рядка


def _fit(descriptions: list[str], budget: int) -> list[str]:
    result = list(descriptions)
    while _total(result) > budget:
        by_length = sorted(range(len(result)), key=lambda i: _length(result[i]), reverse=True)
        with_list = next((i for i in by_length if _without_last_item(result[i]) is not None), None)
        if with_list is not None:
            result[with_list] = _without_last_item(result[with_list])
            continue
        longest = by_length[0]
        size = _length(result[longest])
        if size <= _MIN_DESCRIPTION_CHARS:
            return _drop_last(result, budget)
        target = max(_MIN_DESCRIPTION_CHARS, size - (_total(result) - budget))
        result[longest] = _cut(result[longest], target)
    return result


def _without_last_item(description: str) -> str | None:
    """Опис без останнього пункту списку; None — якщо списку немає або лишився один пункт."""
    lines = description.split("\n")
    hidden = 0
    if more := _MORE_RE.match(lines[-1]):
        hidden = int(more.group(1))
        lines.pop()
    if sum(line.startswith(_ITEM) for line in lines) < 2 or not lines[-1].startswith(_ITEM):
        return None
    lines[-1] = f"{_ITEM}… і ще {hidden + 1}"
    return "\n".join(lines)


def _cut(text: str, limit: int) -> str:
    while _length(text) > limit - 1:
        text = text[:-1]
    return text.rstrip() + "…"


def _drop_last(descriptions: list[str], budget: int) -> list[str]:
    kept = list(descriptions)
    while len(kept) > 1:
        kept.pop()
        note = f"\n… і ще {len(descriptions) - len(kept)} зауважень не вмістилося"
        if _total([*kept[:-1], kept[-1] + note]) <= budget:
            kept[-1] += note
            break
    return kept
