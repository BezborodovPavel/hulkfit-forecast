"""Расчётная модель прогноза выручки Hulk Fit.

Методика с 01.12.2026 (бэктест 2025-06..2026-11, rolling-origin):
- Компонент А (продления): карты, истекающие в месяце, по давности последнего визита
  на 1-е число месяца (для будущего месяца — на дату расчёта): А ≤7 дн., В 8–14, С 15–30,
  D 31–90, Н — без визитов 90 дней × доля
  продливших в тех же категориях за 12 закрытых месяцев (calibration.py) × чек продления за 3 мес.
- Компонент Б (возобновления) и В (новые): среднее за 12 мес. по факту продаж карт
  (ТипПродления); Б — в картах × чек возобновления за 3 мес., В — в деньгах. Сезонные индексы
  в бэктесте точность не улучшили (MAPE итога 14,0 % против 11,4 % без них) — не применяются.
- Прочие карты: разница «подразделение карт − сегмент карт» за 3 мес.
- Отделы: среднее 3 мес. с фильтром выбросов, без сезонного коэффициента.
"""

from __future__ import annotations
import datetime
import statistics
from datetime import date
from typing import Any

# ── Константы модели ──────────────────────────────────────────────────────────

# Категории давности последнего визита на дату расчёта: (ключ, верхняя граница дней)
RECENCY_CATEGORIES = ("А", "В", "С", "D", "Н")
RECENCY_LABELS = {
    "А": "А — визит за 7 дней",
    "В": "В — 8–14 дней",
    "С": "С — 15–30 дней",
    "D": "D — 31–90 дней",
    "Н": "Н — без визитов 90 дней",
}

# Запасные ставки продления, если калибровка недоступна (<3 закрытых месяцев):
# доля продливших по категориям на 1-е число, 2025-06..2026-11 (4 329 карт, ноябрь ещё не закрыт)
RETENTION_FALLBACK = {"А": 0.556, "В": 0.376, "С": 0.169, "D": 0.069, "Н": 0.124}
CALIBRATION_MONTHS = 12       # закрытых месяцев для ставок продления
CALIBRATION_MIN_MONTHS = 3    # меньше — используем RETENTION_FALLBACK

HISTORY_MONTHS = 12           # среднее для Б и В
CHECK_MONTHS = 3              # средний чек — последние закрытые месяцы
DEPT_MONTHS = 3               # среднее по отделам

PT_BUFFER_RUNWAY_THRESHOLD = 1.5
PT_CONSUMPTION_PER_MONTH = 1703  # fallback; перезаписывается из Q6

EXCLUDED_PERIODS = {"2025-03"}            # ремонт: клуб работал 1 день
ANOMALY_PERIODS = {"2025-04", "2025-05"}  # послеремонтный всплеск и пустое окно визитов
SKIP_PERIODS = EXCLUDED_PERIODS | ANOMALY_PERIODS

TYPE_RENEWAL, TYPE_REACTIVATION, TYPE_NEW = "Продление", "Возобновление", "Новое"
CARD_TYPES = (TYPE_RENEWAL, TYPE_REACTIVATION, TYPE_NEW)

MONTH_NAMES_RU = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель",
    5: "Май", 6: "Июнь", 7: "Июль", 8: "Август",
    9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь",
}
MONTH_SHORT_RU = {
    1: "Янв", 2: "Фев", 3: "Мар", 4: "Апр",
    5: "Май", 6: "Июн", 7: "Июл", 8: "Авг",
    9: "Сен", 10: "Окт", 11: "Ноя", 12: "Дек",
}


# ── Вспомогательные функции ───────────────────────────────────────────────────

def _month_key(d: date) -> str:
    return d.strftime("%Y-%m")


def _month_add(d: date, months: int) -> date:
    m = d.month + months
    y = d.year
    while m <= 0:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    return date(y, m, 1)


def _months_diff(earlier: date, later: date) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def _key_add(key: str, months: int) -> str:
    y, m = (int(x) for x in key.split("-"))
    return _month_add(date(y, m, 1), months).strftime("%Y-%m")


def _history(series: dict[str, float], target: date, n: int) -> list[float]:
    """Последние n доступных месяцев до target (исключая аномальные), от свежих к старым."""
    out: list[float] = []
    m = _month_add(target, -1)
    for _ in range(60):
        k = _month_key(m)
        if k not in SKIP_PERIODS and k in series:
            out.append(series[k])
        if len(out) >= n:
            break
        m = _month_add(m, -1)
    return out


def _type_series(types_history: list[dict], typ: str, field: str) -> dict[str, float]:
    """{YYYY-MM: значение} для типа продажи карт (field: cards | revenue)."""
    return {_month_key(r["month"]): float(r[field]) for r in types_history if r["type"] == typ}


def avg_checks(types_history: list[dict], target: date) -> dict[str, float]:
    """Средний чек по типам за CHECK_MONTHS последних закрытых месяцев (руб.)."""
    out: dict[str, float] = {}
    for typ in CARD_TYPES:
        revs = _history(_type_series(types_history, typ, "revenue"), target, CHECK_MONTHS)
        cnts = _history(_type_series(types_history, typ, "cards"), target, CHECK_MONTHS)
        out[typ] = (sum(revs) / sum(cnts)) if cnts and sum(cnts) > 0 else 0.0
    return out


# ── Компонент А: продления ────────────────────────────────────────────────────

def calc_component_a(
    base: dict[str, int],
    rates: dict[str, float],
    avg_check: float,
) -> dict[str, Any]:
    """
    base: карты, истекающие в месяце, по давности визита на дату расчёта {"А","В","С","D","Н"}.
    rates: доля продливших по тем же категориям (калибровка за 12 закрытых месяцев).
    """
    renewals_by_cat = {c: base.get(c, 0) * rates.get(c, 0.0) for c in RECENCY_CATEGORIES}
    total_renewals = sum(renewals_by_cat.values())
    total_expiring = sum(base.get(c, 0) for c in RECENCY_CATEGORIES)
    renewal_rate = total_renewals / total_expiring if total_expiring > 0 else 0.0
    revenue = total_renewals * avg_check / 1000

    return {
        "base": {c: base.get(c, 0) for c in RECENCY_CATEGORIES},
        "labels": RECENCY_LABELS,
        "rates": {c: round(rates.get(c, 0.0), 3) for c in RECENCY_CATEGORIES},
        "total_expiring": total_expiring,
        "renewals_by_cat": {c: round(v) for c, v in renewals_by_cat.items()},
        "total_renewals": round(total_renewals),
        "renewal_rate": renewal_rate,
        "avg_check": round(avg_check),
        "revenue_k": round(revenue, 1),
    }


# ── Компонент Б: возобновления ────────────────────────────────────────────────

def _history_rows(series: dict[str, float], target: date, n: int) -> list[dict]:
    """Строки истории для таблицы: [{month_key, label, value}] от старых к свежим."""
    rows: list[dict] = []
    m = _month_add(target, -1)
    for _ in range(60):
        k = _month_key(m)
        if k in series:
            rows.append({"month": k, "label": f"{MONTH_SHORT_RU[m.month]} {str(m.year)[2:]}",
                         "value": series[k], "skipped": k in SKIP_PERIODS})
        if len([r for r in rows if not r["skipped"]]) >= n:
            break
        m = _month_add(m, -1)
    return list(reversed(rows))


def calc_component_b(types_history: list[dict], target_month: date, avg_check: float) -> dict[str, Any]:
    cnt = _type_series(types_history, TYPE_REACTIVATION, "cards")
    hist = _history(cnt, target_month, HISTORY_MONTHS)
    mean_cards = statistics.mean(hist) if hist else 0.0
    returns = mean_cards
    return {
        "history": _history_rows(cnt, target_month, HISTORY_MONTHS),
        "mean_cards": round(mean_cards, 1),
        "total_returns": round(returns, 1),
        "avg_check": round(avg_check),
        "revenue_k": round(returns * avg_check / 1000, 1),
    }


# ── Компонент В: новые ────────────────────────────────────────────────────────

def calc_component_c(types_history: list[dict], target_month: date) -> dict[str, Any]:
    rev = {k: v / 1000 for k, v in _type_series(types_history, TYPE_NEW, "revenue").items()}
    hist = _history(rev, target_month, HISTORY_MONTHS)
    mean_k = statistics.mean(hist) if hist else 0.0
    return {
        "history": _history_rows(rev, target_month, HISTORY_MONTHS),
        "mean_k": round(mean_k, 1),
        "revenue_k": round(mean_k, 1),
    }


# ── Прочие карты: подразделение шире сегмента ─────────────────────────────────

def calc_other_cards(sales: list[dict], types_history: list[dict], target_month: date, dept_cards: str) -> dict[str, Any]:
    """Разница между выручкой подразделения карт (Q3) и суммой продаж сегмента (Q7), среднее за 3 мес."""
    dept = {_month_key(r["month"]): r["revenue"] / 1000 for r in sales if r["dept"] == dept_cards}
    seg: dict[str, float] = {}
    for r in types_history:
        if r["type"] not in CARD_TYPES:
            continue  # как в бэктесте: только три типа продления
        k = _month_key(r["month"])
        seg[k] = seg.get(k, 0.0) + float(r["revenue"]) / 1000
    diff = {k: dept[k] - seg[k] for k in dept if k in seg}
    hist = _history(diff, target_month, DEPT_MONTHS)
    value = max(statistics.mean(hist), 0.0) if hist else 0.0
    return {"revenue_k": round(value, 1), "months": len(hist)}


# ── Прочие отделы ─────────────────────────────────────────────────────────────

def _safe_mean(values: list[float]) -> float:
    return statistics.mean(values) if values else 0.0


def calc_other_depts(
    sales: list[dict],
    target_month: date,
    dept_cards: str,
) -> dict[str, float]:
    """
    Средняя выручка по каждому отделу за последние 3 доступных месяца
    (исключая аномальные периоды и подразделение клубных карт из настроек).
    Месяцы-выбросы (>1.5× медианы) автоматически исключаются. Без сезонных поправок.
    Возвращает словарь {отдел: средняя выручка тыс. руб.}.
    """
    dept_months: dict[str, dict[str, float]] = {}

    for row in sales:
        dept = row["dept"]
        if not dept or dept == dept_cards:
            continue
        mk = _month_key(row["month"])
        if mk in SKIP_PERIODS:
            continue
        months_ago = _months_diff(row["month"], target_month)
        if months_ago < 1 or months_ago > DEPT_MONTHS:
            continue
        dept_months.setdefault(dept, {})[mk] = row["revenue"] / 1000

    result: dict[str, float] = {}
    for dept, months in dept_months.items():
        if not months:
            continue
        values = list(months.values())
        # Фильтрация выбросов: если значение >1.5× медианы — исключаем
        if len(values) >= 3:
            med = statistics.median(values)
            if med > 0:
                filtered = [v for v in values if v <= 1.5 * med]
                if len(filtered) >= 2:
                    values = filtered
        result[dept] = round(_safe_mean(values), 1)
    return result


def calc_fitness(avg_k: float, pt_runway: float) -> float:
    """Фитнес-услуги: среднее 3 мес.; снижение на 20 % при избытке ПТ-буфера."""
    value = avg_k
    if pt_runway > PT_BUFFER_RUNWAY_THRESHOLD:
        value *= 0.80
    return round(value, 1)


# ── ПТ-буфер ──────────────────────────────────────────────────────────────────

def calc_pt_buffer(pt_rows: list[dict], consumption: float | None = None) -> dict[str, Any]:
    # Отбор ПТ сделан в Q4 по сегментам из настроек — тот же набор, что в Q6
    sessions = sum(row["sessions"] for row in pt_rows)
    eff_consumption = consumption if (consumption and consumption > 0) else PT_CONSUMPTION_PER_MONTH
    runway = sessions / eff_consumption
    warning = runway > PT_BUFFER_RUNWAY_THRESHOLD
    return {
        "sessions": round(sessions),
        "consumption": round(eff_consumption),
        "runway": round(runway, 2),
        "warning": warning,
        "rows": sorted([r for r in pt_rows if r["sessions"] >= 1], key=lambda r: r["sessions"], reverse=True),
    }


# ── Исторические данные для графика ──────────────────────────────────────────

def build_chart_data(sales: list[dict], target_month: date, dept_cards: str, dept_fitness: str) -> dict[str, Any]:
    """Строит данные для графика выручки по отделам (последние 12 месяцев)."""
    from collections import defaultdict

    labels = []
    months_seq = []
    for i in range(12, 0, -1):
        m = _month_add(date(target_month.year, target_month.month, 1), -i)
        months_seq.append(m)
        labels.append(f"{MONTH_SHORT_RU[m.month]} {str(m.year)[2:]}")

    by_month_dept: dict[str, dict[str, float]] = defaultdict(dict)
    totals: dict[str, float] = defaultdict(float)

    for row in sales:
        mk = _month_key(row["month"])
        by_month_dept[mk][row["dept"]] = row["revenue"] / 1000
        totals[row["dept"]] += row["revenue"]

    # Карты и фитнес-услуги (из настроек) первыми, прочие отделы — по убыванию выручки
    others = sorted((d for d in totals if d and d not in (dept_cards, dept_fitness)),
                    key=lambda d: totals[d], reverse=True)
    dept_order = [dept_cards, dept_fitness] + others
    palette = ["#ffa94d", "#cc99ff", "#ffdd57", "#80c8c8", "#aaaaaa", "#ff6b6b", "#e0e0e0"]
    colors = {dept_cards: "#39FF14", dept_fitness: "#6eb3ff"}
    for i, d in enumerate(others):
        colors[d] = palette[i % len(palette)]

    datasets = []
    for dept in dept_order:
        data = []
        for m in months_seq:
            mk = _month_key(m)
            data.append(round(by_month_dept.get(mk, {}).get(dept, 0), 1))
        if any(v > 0 for v in data):
            datasets.append({
                "label": dept,
                "data": data,
                "backgroundColor": colors.get(dept, "#888"),
            })

    return {"labels": labels, "datasets": datasets}


# ── Главная сборка ────────────────────────────────────────────────────────────

def build_forecast(
    target_month: date,
    base: dict[str, int],
    rates: dict[str, float],
    calibration: dict[str, Any],
    types_history: list[dict],
    sales: list[dict],
    pt_rows: list[dict],
    ai_results: dict,
    pt_consumption: float | None = None,
    dept_cards: str = "Клубные карты",
    dept_fitness: str = "Фитнес-услуги",
) -> dict[str, Any]:
    """Собирает итоговую структуру данных для шаблона. Подразделения — из настроек."""
    m = target_month.month
    checks = avg_checks(types_history, target_month)

    comp_a = calc_component_a(base, rates, checks[TYPE_RENEWAL])
    comp_a["calibration"] = calibration
    comp_a["retention_note"] = ai_results.get("retention_note")

    comp_b = calc_component_b(types_history, target_month, checks[TYPE_REACTIVATION])
    comp_c = calc_component_c(types_history, target_month)
    other_cards = calc_other_cards(sales, types_history, target_month, dept_cards)

    pt = calc_pt_buffer(pt_rows, consumption=pt_consumption)

    depts = calc_other_depts(sales, target_month, dept_cards)
    fitness = calc_fitness(depts.get(dept_fitness, 0), pt["runway"])
    depts[dept_fitness] = fitness

    cards_total = comp_a["revenue_k"] + comp_b["revenue_k"] + comp_c["revenue_k"] + other_cards["revenue_k"]
    other_total = sum(v for k, v in depts.items() if k != dept_fitness)
    total = cards_total + fitness + other_total

    chart = build_chart_data(sales, target_month, dept_cards, dept_fitness)

    return {
        "target_month": target_month.strftime("%Y-%m"),
        "target_month_display": f"{MONTH_NAMES_RU[m]} {target_month.year}",
        "computed_at": datetime.datetime.now().strftime("%d.%m.%Y %H:%M"),
        "method": "2026-12",
        "comp_a": comp_a,
        "comp_b": comp_b,
        "comp_c": comp_c,
        "other_cards": other_cards,
        "depts": depts,
        "pt": pt,
        "avg_check": {k: round(v) for k, v in checks.items()},
        "cards_total_k": round(cards_total, 1),
        "other_total_k": round(other_total + fitness, 1),
        "total_k": round(total, 1),
        "risks": ai_results.get("risks"),
        "ai_comment": ai_results.get("comment"),
        "chart": chart,
        "dept_cards": dept_cards,
        "dept_fitness": dept_fitness,
    }
