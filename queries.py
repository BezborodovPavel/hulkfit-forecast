"""Запросы к 1С FitClub через MCP execute_1c_query; отборы — по сегментам из настроек."""

from __future__ import annotations
import asyncio
import os
import json
import logging
from datetime import date, datetime
from typing import Any

from mcp.client.streamable_http import streamablehttp_client
from mcp import ClientSession

log = logging.getLogger("queries")

# Задаётся из app.py при старте
_MCP_URL: str = "https://mcp1c.hulk.fit/mcp/"
_MCP_TOKEN: str = os.environ.get("MCP_1C_TOKEN", "")


def set_mcp_url(url: str) -> None:
    global _MCP_URL
    _MCP_URL = url


def _fmt(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def parse_1c_date(s: str) -> date | None:
    """Парсит дату из формата 1С '01.07.2024 0:00:00' или ISO '2024-07-01'."""
    if not s:
        return None
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


_RETRIES = 2
_RETRY_DELAY = 2.5


async def _query_1c(query_text: str, params: dict[str, Any]) -> list[dict]:
    """Выполняет 1С-запрос через MCP с retry при ExceptionGroup."""
    last_err: Exception = RuntimeError("no attempts")

    for attempt in range(_RETRIES + 1):
        try:
            async with streamablehttp_client(_MCP_URL, headers=({"Authorization": f"Bearer {_MCP_TOKEN}"} if _MCP_TOKEN else {})) as (r, w, _):
                async with ClientSession(r, w) as sess:
                    await sess.initialize()
                    result = await sess.call_tool("execute_1c_query", {
                        "QueryText": query_text,
                        "Parameters": params,
                    })

            if not result.content:
                return []

            texts = [c.text for c in result.content if hasattr(c, "text")]
            raw = "\n".join(texts)
            try:
                data = json.loads(raw)
            except Exception as parse_err:
                log.warning("Failed to parse 1C response: %s", raw[:300])
                # «Ошибка выполнения инструмента» — intermittent, обрабатываем как retryable
                raise RuntimeError(f"1C response parse error: {raw[:100]}") from parse_err

            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return data.get("data") or data.get("value") or data.get("rows") or []
            return []

        except Exception as e:
            # ExceptionGroup из asyncio.TaskGroup / anyio в Python 3.11+
            cause = e.exceptions[0] if isinstance(e, BaseExceptionGroup) else e
            last_err = cause
            log.warning("1C query error attempt %d/%d: %s", attempt + 1, _RETRIES + 1, cause)
            if attempt < _RETRIES:
                await asyncio.sleep(_RETRY_DELAY * (attempt + 1))

    log.error("1C query failed after %d attempts: %s", _RETRIES + 1, last_err)
    raise last_err


# ── Отборы по сегментам номенклатуры 1С (настройки, settings_store) ──────────
# execute_1c_query не передаёт ссылку по UUID, поэтому сегмент — по наименованию
# (массив &Сегменты...). Дубли имён отсекает Q_CHECK перед расчётом.
def _cards_filter(field: str, alias: str) -> str:
    """Номенклатура — членство (клубная карта) из выбранных сегментов карт."""
    return (
        f"{field}.ТипНоменклатуры = ЗНАЧЕНИЕ(Перечисление.ТипыНоменклатуры.АбонементЧленство)\n"
        f"        И {field} В (ВЫБРАТЬ {alias}.ОбъектСегмента ИЗ РегистрСведений.СоставСегментов КАК {alias}\n"
        f"                    ГДЕ {alias}.Сегмент.Наименование В (&СегментыКарт))"
    )


# УслугаСегмент в РН.ЧленстваПакетыУслуг — услуга ИЛИ сегмент («любая услуга сегмента»).
# Берём услугу из выбранных сегментов либо сегмент, все позиции которого внутри набора
# (вариант «хотя бы одна позиция» тянет «Доступное на вводном занятии»; проверено fitclub-1c-expert).
PT_FILTER = """(ЧП.УслугаСегмент В (ВЫБРАТЬ С.ОбъектСегмента ИЗ РегистрСведений.СоставСегментов КАК С
                         ГДЕ С.Сегмент.Наименование В (&СегментыПТ))
     ИЛИ (ЧП.УслугаСегмент ССЫЛКА Справочник.СегментыНоменклатуры
          И ЧП.УслугаСегмент В (ВЫБРАТЬ Х.Сегмент ИЗ РегистрСведений.СоставСегментов КАК Х)
          И НЕ ЧП.УслугаСегмент В (ВЫБРАТЬ Х2.Сегмент ИЗ РегистрСведений.СоставСегментов КАК Х2
               ГДЕ НЕ Х2.ОбъектСегмента В (ВЫБРАТЬ С2.ОбъектСегмента ИЗ РегистрСведений.СоставСегментов КАК С2
                                          ГДЕ С2.Сегмент.Наименование В (&СегментыПТ)))))"""

# ── Категория давности последнего визита на дату &Дата ────────────────────────
# Визиты берутся за 90 дней до &Дата (строго раньше). А ≤7 дн., В 8–14, С 15–30, D 31–90,
# Н — визитов за 90 дней нет. Та же формула — в Q1 (на дату расчёта) и в Q_STRUCT (на 1-е число
# закрытого месяца), поэтому ставки калибровки применимы к базе прогноза.
def _recency_case(alias: str) -> str:
    return f"""ВЫБОР
        КОГДА {alias}.МаксПосещение ЕСТЬ NULL ТОГДА "Н"
        КОГДА РАЗНОСТЬДАТ({alias}.МаксПосещение, &Дата, ДЕНЬ) <= 7 ТОГДА "А"
        КОГДА РАЗНОСТЬДАТ({alias}.МаксПосещение, &Дата, ДЕНЬ) <= 14 ТОГДА "В"
        КОГДА РАЗНОСТЬДАТ({alias}.МаксПосещение, &Дата, ДЕНЬ) <= 30 ТОГДА "С"
        ИНАЧЕ "D"
    КОНЕЦ"""


_VISITS_JOIN = """ЛЕВОЕ СОЕДИНЕНИЕ Документ.Посещение КАК Пос
        ПО Б.Контрагент = Пос.Контрагент
            И Пос.ДатаПрихода < &Дата
            И Пос.ДатаПрихода >= ДОБАВИТЬКДАТЕ(&Дата, ДЕНЬ, -90)
            И Пос.Проведен = ИСТИНА
            И Пос.ПризнакГость = ЛОЖЬ
            И Пос.ПризнакОтменен = ЛОЖЬ"""

# ── Q1: База окончаний (компонент А) — давность на дату расчёта ──────────────
Q1 = f"""
ВЫБРАТЬ
    {_recency_case("Баз")} КАК КатегорияДавности,
    КОЛИЧЕСТВО(*) КАК КолКарт
ИЗ (
    ВЫБРАТЬ
        Б.Карта КАК Карта,
        МАКСИМУМ(Пос.ДатаПрихода) КАК МаксПосещение
    ИЗ (
        ВЫБРАТЬ
            ЧП.ЧленствоПакетУслуг КАК Карта,
            ЧП.ЧленствоПакетУслуг.Контрагент КАК Контрагент
        ИЗ РегистрСведений.ЧленстваПакетыУслугИтоги КАК ЧП
        ГДЕ
            ЧП.СрокДействия МЕЖДУ &НачалоМес И КОНЕЦПЕРИОДА(&КонецМес, ДЕНЬ)
            И {_cards_filter("ЧП.ЧленствоПакетУслуг.Номенклатура", "СгК")}
    ) КАК Б
        {_VISITS_JOIN}
    СГРУППИРОВАТЬ ПО Б.Карта
) КАК Баз
СГРУППИРОВАТЬ ПО
    {_recency_case("Баз")}
"""

# ── Q_STRUCT: калибровка ставок продления за закрытый месяц ───────────────────
# Карты, истёкшие в месяце, по давности визита на 1-е число (&Дата = &НачалоМес) и признак
# «продлил»: новая карта из сегмента активирована в окне −30/+14 дней от окончания.
# Один месяц ≈ 5–10 с; за год одним запросом MCP не отвечает — calibration.py ходит помесячно.
Q_STRUCT = f"""
ВЫБРАТЬ
    {_recency_case("Баз")} КАК КатегорияДавности,
    КОЛИЧЕСТВО(*) КАК КолКарт,
    СУММА(Баз.Продлил) КАК Продлили
ИЗ (
    ВЫБРАТЬ
        Б.Карта КАК Карта,
        МАКСИМУМ(Пос.ДатаПрихода) КАК МаксПосещение,
        МАКСИМУМ(Б.Продлил) КАК Продлил
    ИЗ (
        ВЫБРАТЬ
            ЧП.ЧленствоПакетУслуг КАК Карта,
            ЧП.ЧленствоПакетУслуг.Контрагент КАК Контрагент,
            МАКСИМУМ(ВЫБОР КОГДА СлК.ЧленствоПакетУслуг ЕСТЬ NULL ТОГДА 0 ИНАЧЕ 1 КОНЕЦ) КАК Продлил
        ИЗ РегистрСведений.ЧленстваПакетыУслугИтоги КАК ЧП
            ЛЕВОЕ СОЕДИНЕНИЕ РегистрСведений.ЧленстваПакетыУслугИтоги КАК СлК
            ПО СлК.ЧленствоПакетУслуг.Контрагент = ЧП.ЧленствоПакетУслуг.Контрагент
                И СлК.ДатаАктивации МЕЖДУ ДОБАВИТЬКДАТЕ(ЧП.СрокДействия, ДЕНЬ, -30)
                                        И ДОБАВИТЬКДАТЕ(ЧП.СрокДействия, ДЕНЬ, 14)
                И СлК.ЧленствоПакетУслуг <> ЧП.ЧленствоПакетУслуг
                И {_cards_filter("СлК.ЧленствоПакетУслуг.Номенклатура", "СгС")}
        ГДЕ
            ЧП.СрокДействия МЕЖДУ &НачалоМес И КОНЕЦПЕРИОДА(&КонецМес, ДЕНЬ)
            И {_cards_filter("ЧП.ЧленствоПакетУслуг.Номенклатура", "СгК")}
        СГРУППИРОВАТЬ ПО ЧП.ЧленствоПакетУслуг, ЧП.ЧленствоПакетУслуг.Контрагент
    ) КАК Б
        {_VISITS_JOIN}
    СГРУППИРОВАТЬ ПО Б.Карта
) КАК Баз
СГРУППИРОВАТЬ ПО
    {_recency_case("Баз")}
"""

# ── Q7: продажи карт сегмента по месяцам и типу продления (компоненты Б, В, чеки) ──
Q7 = f"""
ВЫБРАТЬ
    НАЧАЛОПЕРИОДА(Реал.Период, МЕСЯЦ) КАК Месяц,
    ПРЕДСТАВЛЕНИЕ(Реал.ЧленствоПакетУслуг.ТипПродления) КАК ТипПродления,
    КОЛИЧЕСТВО(РАЗЛИЧНЫЕ Реал.ЧленствоПакетУслуг) КАК Карт,
    СУММА(Реал.Стоимость) КАК Выручка
ИЗ
    РегистрНакопления.ПродажиСебестоимость КАК Реал
ГДЕ
    Реал.Период МЕЖДУ &НачалоПериода И КОНЕЦПЕРИОДА(&КонецМес, ДЕНЬ)
    И {_cards_filter("Реал.Номенклатура", "СгК")}
СГРУППИРОВАТЬ ПО
    НАЧАЛОПЕРИОДА(Реал.Период, МЕСЯЦ),
    ПРЕДСТАВЛЕНИЕ(Реал.ЧленствоПакетУслуг.ТипПродления)
УПОРЯДОЧИТЬ ПО Месяц
"""

# ── Q3: Продажи по подразделениям ────────────────────────────────────────────
Q3 = """
ВЫБРАТЬ
    НАЧАЛОПЕРИОДА(Реал.Период, МЕСЯЦ) КАК Месяц,
    Реал.Номенклатура.Подразделение.Наименование КАК Подразделение,
    СУММА(Реал.СтоимостьОборот) КАК Выручка,
    КОЛИЧЕСТВО(РАЗЛИЧНЫЕ Реал.Контрагент) КАК КолКлиентов
ИЗ
    РегистрНакопления.ПродажиСебестоимость.Обороты(&НачалоПериода, КОНЕЦПЕРИОДА(&КонецМес, ДЕНЬ), Месяц, ) КАК Реал
СГРУППИРОВАТЬ ПО
    НАЧАЛОПЕРИОДА(Реал.Период, МЕСЯЦ),
    Реал.Номенклатура.Подразделение.Наименование
УПОРЯДОЧИТЬ ПО Месяц, Подразделение
"""

# ── Q4: Буфер ПТ-пакетов ──────────────────────────────────────────────────────
Q4 = f"""
ВЫБРАТЬ
    ПРЕДСТАВЛЕНИЕ(ЧП.УслугаСегмент) КАК Сегмент,
    КОЛИЧЕСТВО(РАЗЛИЧНЫЕ ЧП.Основание) КАК КолПакетов,
    СУММА(ЧП.КоличествоОстаток) КАК ОстатокСессий
ИЗ
    РегистрНакопления.ЧленстваПакетыУслуг.Остатки(&НаДату, ) КАК ЧП
ГДЕ
    ЧП.КоличествоОстаток > 0
    И {PT_FILTER}
СГРУППИРОВАТЬ ПО ПРЕДСТАВЛЕНИЕ(ЧП.УслугаСегмент)
УПОРЯДОЧИТЬ ПО ОстатокСессий УБЫВ
"""

# ── Q6: Потребление ПТ-сессий по месяцам ─────────────────────────────────────
# Ввод начальных остатков (списание старых остатков) — не потребление: периодичность
# Регистратор, чтобы его исключить. Февраль–октябрь 2026 с исключением и без совпали.
Q6 = f"""
ВЫБРАТЬ
    НАЧАЛОПЕРИОДА(ЧП.Период, МЕСЯЦ) КАК Месяц,
    СУММА(ЧП.КоличествоРасход) КАК СессийПотреблено
ИЗ
    РегистрНакопления.ЧленстваПакетыУслуг.Обороты(&НачалоПериода, КОНЕЦПЕРИОДА(&КонецПериода, ДЕНЬ), Регистратор, ) КАК ЧП
ГДЕ
    НЕ ЧП.Регистратор ССЫЛКА Документ.ВводНачальныхОстатков
    И {PT_FILTER}
СГРУППИРОВАТЬ ПО НАЧАЛОПЕРИОДА(ЧП.Период, МЕСЯЦ)
УПОРЯДОЧИТЬ ПО Месяц
"""


# ── Справочники для настроек ─────────────────────────────────────────────────
# Список сегментов строится по составу (list_nomenclature_segments не показывает
# сегменты членств). Записей > 1 — в 1С несколько сегментов с этим именем.
Q_SEGMENTS = """
ВЫБРАТЬ
    С.Сегмент.Наименование КАК Имя,
    КОЛИЧЕСТВО(РАЗЛИЧНЫЕ С.Сегмент) КАК Записей,
    КОЛИЧЕСТВО(РАЗЛИЧНЫЕ С.ОбъектСегмента) КАК Позиций,
    СУММА(ВЫБОР КОГДА С.ОбъектСегмента.ТипНоменклатуры = ЗНАЧЕНИЕ(Перечисление.ТипыНоменклатуры.АбонементЧленство)
        ТОГДА 1 ИНАЧЕ 0 КОНЕЦ) КАК Членств
ИЗ
    РегистрСведений.СоставСегментов КАК С
ГДЕ
    С.Сегмент ССЫЛКА Справочник.СегментыНоменклатуры
СГРУППИРОВАТЬ ПО
    С.Сегмент.Наименование
"""

Q_DEPTS = """
ВЫБРАТЬ П.Наименование КАК Имя
ИЗ Справочник.Подразделения КАК П
ГДЕ НЕ П.ПометкаУдаления
УПОРЯДОЧИТЬ ПО Имя
"""

# Проверка выбранных сегментов перед расчётом: есть ли и не задвоены ли имена
Q_CHECK = """
ВЫБРАТЬ
    С.Сегмент.Наименование КАК Имя,
    КОЛИЧЕСТВО(РАЗЛИЧНЫЕ С.Сегмент) КАК Записей
ИЗ
    РегистрСведений.СоставСегментов КАК С
ГДЕ
    С.Сегмент ССЫЛКА Справочник.СегментыНоменклатуры
    И С.Сегмент.Наименование В (&Имена)
СГРУППИРОВАТЬ ПО
    С.Сегмент.Наименование
"""


class SettingsError(RuntimeError):
    """Выбранные в настройках сегменты нельзя применить — расчёт не делаем."""


async def list_segments() -> list[dict]:
    rows = await _query_1c(Q_SEGMENTS, {})
    out = []
    for r in rows:
        name = str(r.get("Имя") or "")
        if not name.strip():
            continue
        out.append({
            "name": name,
            "dups": int(r.get("Записей", 0) or 0),
            "items": int(r.get("Позиций", 0) or 0),
            "cards": int(r.get("Членств", 0) or 0),
        })
    out.sort(key=lambda r: r["name"].lower())
    return out


async def list_departments() -> list[str]:
    rows = await _query_1c(Q_DEPTS, {})
    return [str(r.get("Имя")) for r in rows if r.get("Имя")]


async def check_segments(names: list[str]) -> None:
    rows = await _query_1c(Q_CHECK, {"Имена": names})
    found = {str(r.get("Имя")): int(r.get("Записей", 0) or 0) for r in rows}
    missing = [n for n in names if n not in found]
    dups = [n for n, c in found.items() if c > 1]
    problems = []
    if missing:
        problems.append("нет в 1С (или пустой состав): " + ", ".join(f"«{n}»" for n in missing))
    if dups:
        problems.append("в 1С несколько сегментов с именем: " + ", ".join(f"«{n}»" for n in dups))
    if problems:
        raise SettingsError("Сегменты из настроек не применимы — " + "; ".join(problems)
                            + ". Исправьте выбор на странице «Настройки».")


# ── Публичные функции ─────────────────────────────────────────────────────────

async def get_base_expires(start: date, end: date, as_of: date, cards: list[str]) -> dict[str, int]:
    """Q1 → {"А": N, "В": N, "С": N, "D": N, "Н": N} — давность визита на as_of (визиты строго раньше)."""
    rows = await _query_1c(Q1, {"НачалоМес": _fmt(start), "КонецМес": _fmt(end), "Дата": _fmt(as_of), "СегментыКарт": cards})
    result: dict[str, int] = {"А": 0, "В": 0, "С": 0, "D": 0, "Н": 0}
    for row in rows:
        cat = str(row.get("КатегорияДавности", ""))
        n = int(row.get("КолКарт", 0) or 0)
        if cat in result:
            result[cat] = n
    return result


async def get_renewal_struct(start: date, end: date, cards: list[str]) -> dict[str, list[int]]:
    """Q_STRUCT за закрытый месяц → {категория на 1-е число: [карт, продлили]}."""
    rows = await _query_1c(Q_STRUCT, {"НачалоМес": _fmt(start), "КонецМес": _fmt(end), "Дата": _fmt(start), "СегментыКарт": cards})
    result: dict[str, list[int]] = {}
    for row in rows:
        cat = str(row.get("КатегорияДавности", ""))
        if cat:
            result[cat] = [int(row.get("КолКарт", 0) or 0), int(row.get("Продлили", 0) or 0)]
    return result


async def get_types_history(start: date, end: date, cards: list[str]) -> list[dict]:
    """Q7 → [{month: date, type: str, cards: int, revenue: float}, ...] по сегменту карт."""
    rows = await _query_1c(Q7, {"НачалоПериода": _fmt(start), "КонецМес": _fmt(end), "СегментыКарт": cards})
    result = []
    for row in rows:
        d = parse_1c_date(str(row.get("Месяц", "")))
        if d:
            result.append({
                "month": d,
                "type": str(row.get("ТипПродления", "")),
                "cards": int(row.get("Карт", 0) or 0),
                "revenue": float(row.get("Выручка", 0) or 0),
            })
    return result


async def get_sales_by_dept(start: date, end: date) -> list[dict]:
    """Q3 → [{month: date, dept: str, revenue: float, clients: int}, ...]"""
    rows = await _query_1c(Q3, {"НачалоПериода": _fmt(start), "КонецМес": _fmt(end)})
    result = []
    for row in rows:
        d = parse_1c_date(str(row.get("Месяц", "")))
        if d:
            result.append({
                "month": d,
                "dept": str(row.get("Подразделение", "")),
                "revenue": float(row.get("Выручка", 0) or 0),
                "clients": int(row.get("КолКлиентов", 0) or 0),
            })
    return result


async def get_pt_buffer(as_of: date, pt: list[str]) -> list[dict]:
    """Q4 → [{segment: str, packages: int, sessions: float}, ...] — только сегменты ПТ из настроек."""
    rows = await _query_1c(Q4, {"НаДату": _fmt(as_of), "СегментыПТ": pt})
    return [
        {
            "segment": str(row.get("Сегмент", "")),
            "packages": int(row.get("КолПакетов", 0) or 0),
            "sessions": float(row.get("ОстатокСессий", 0) or 0),
        }
        for row in rows
    ]


async def get_pt_consumption(start: date, end: date, pt: list[str]) -> float:
    """
    Q6 → среднемесячное потребление ПТ-сессий за период.
    Используется вместо константы PT_CONSUMPTION_PER_MONTH.
    Fallback: 1703 если запрос не вернул данных.
    """
    rows = await _query_1c(Q6, {"НачалоПериода": _fmt(start), "КонецПериода": _fmt(end), "СегментыПТ": pt})
    values = [float(r.get("СессийПотреблено", 0) or 0) for r in rows if r.get("СессийПотреблено")]
    if not values:
        raise RuntimeError("Q6 вернул пустой расход ПТ")
    return round(sum(values) / len(values), 1)


async def fetch_all(
    target_month: date,
    cfg: dict,
    today: date | None = None,
) -> tuple[dict, list, list, list, float]:
    """
    Проверяет сегменты из настроек (SettingsError — расчёт не делаем),
    затем параллельно выполняет 5 запросов.
    Возвращает (base, types_history, sales, pt_buffer, pt_consumption).
    Любой отказ 1С — исключение (без подмены дефолтами: страница с нулями хуже ошибки).
    """
    await check_segments(sorted({n for k in ("cards", "pt") for n in cfg[k]}))
    cards, pt = cfg["cards"], cfg["pt"]
    from calendar import monthrange
    import datetime as dt

    today = today or dt.date.today()
    target_start = date(target_month.year, target_month.month, 1)
    target_end = date(target_month.year, target_month.month, monthrange(target_month.year, target_month.month)[1])
    prev_month_end = target_start - dt.timedelta(days=1)

    # Q1: карты, истекающие в прогнозируемом месяце; давность визита — на 1-е число этого месяца
    # (визиты строго раньше &Дата), как в калибровке ставок, в какой бы день месяца ни шёл расчёт
    # (сам состав карт за месяц меняться может: заморозки сдвигают СрокДействия). Для будущего
    # месяца берём сегодня — база устареет к его началу.
    q1_as_of = min(today, target_start)

    # Q7: продажи карт по типам — с 2024-01 (история для таблиц и средних) до конца прошлого месяца
    q7_start = date(2024, 1, 1)
    q7_end = prev_month_end

    # Q3: 13 месяцев назад → конец прошлого месяца (КОНЕЦПЕРИОДА — последний день включён)
    q3_start = _month_add(target_start, -13)
    q3_end = prev_month_end

    # Q4: остаток на начало прогнозируемого месяца. Дата без времени в Остатки() — начало дня,
    # поэтому prev_month_end теряла движения последнего дня (сверка с отчётом «Пакеты услуг» 04.11.2026)
    q4_date = target_start

    # Q6: потребление ПТ — последние 3 полностью завершённых месяца
    last_full_month_end = date(today.year, today.month, 1) - dt.timedelta(days=1)
    q6_end = last_full_month_end
    q6_start = _month_add(date(last_full_month_end.year, last_full_month_end.month, 1), -2)

    results = await asyncio.gather(
        get_base_expires(target_start, target_end, q1_as_of, cards),
        get_types_history(q7_start, q7_end, cards),
        get_sales_by_dept(q3_start, q3_end),
        get_pt_buffer(q4_date, pt),
        get_pt_consumption(q6_start, q6_end, pt),
        return_exceptions=True,
    )
    names = ("Q1 base_expires", "Q7 types_history", "Q3 sales_by_dept", "Q4 pt_buffer", "Q6 pt_consumption")
    for name, res in zip(names, results):
        if isinstance(res, Exception):
            log.error("1C query %s failed: %s", name, res)
            raise RuntimeError(f"запрос {name} не выполнен: {res}") from res
    return tuple(results)


def _month_add(d: date, months: int) -> date:
    """Добавляет/вычитает месяцы от первого числа месяца."""
    m = d.month + months
    y = d.year
    while m <= 0:
        m += 12
        y -= 1
    while m > 12:
        m -= 12
        y += 1
    return date(y, m, 1)
