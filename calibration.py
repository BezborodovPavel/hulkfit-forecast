"""Калибровка ставок продления (компонент А).

Ставка категории = доля карт, продлённых в окне −30/+14 дней от окончания, среди карт,
истёкших в закрытом месяце, по давности визита на 1-е число этого месяца (Q_STRUCT).
Окно последнего месяца закрывается 14-го числа следующего, поэтому «закрытые» месяцы —
до M-2 включительно, где M — прогнозируемый месяц (но не позже месяца, предшествующего текущему).

Данные закрытого месяца не меняются — кэшируются в FORECAST_DATA_DIR/calibration/<fingerprint>/YYYY-MM.json
(ключ — отборы карт из настроек). Один месяц Q_STRUCT ≈ 5–10 с, поэтому после выкладки или смены
отборов кэш прогревают из консоли: `python -m calibration [YYYY-MM]` (внутри контейнера), иначе
первый расчёт месяца ждёт до 12 запросов подряд.
"""

from __future__ import annotations

import json
import logging
import os
from calendar import monthrange
from datetime import date
from pathlib import Path
from typing import Any

import queries
import calculator as calc

log = logging.getLogger("calibration")

DATA_DIR = Path(os.environ.get("FORECAST_DATA_DIR", "/app/data")) / "calibration"
# Входит в ключ кэша: менять при правке Q_STRUCT, порогов давности или окна продления
CALIB_VERSION = "2026-12a"


def _month_add(d: date, months: int) -> date:
    m = d.month + months
    y = d.year
    while m <= 0:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    return date(y, m, 1)


def _cache_dir(cards: list[str]) -> Path:
    import hashlib
    key = hashlib.sha1(json.dumps([CALIB_VERSION, sorted(cards)], ensure_ascii=False).encode()).hexdigest()[:12]
    return DATA_DIR / key


def closed_months(target_month: date, today: date, n: int = calc.CALIBRATION_MONTHS) -> list[str]:
    """n закрытых месяцев: до min(M-2, текущий-2), без исключённых периодов, от свежих к старым."""
    last = min(_month_add(target_month, -2), _month_add(date(today.year, today.month, 1), -2))
    out: list[str] = []
    m = last
    while len(out) < n and m >= date(2025, 6, 1):
        k = m.strftime("%Y-%m")
        if k not in calc.SKIP_PERIODS:
            out.append(k)
        m = _month_add(m, -1)
    return out


async def _fetch_month(month_key: str, cards: list[str]) -> dict:
    y, m = (int(x) for x in month_key.split("-"))
    start = date(y, m, 1)
    end = date(y, m, monthrange(y, m)[1])
    rows = await queries.get_renewal_struct(start, end, cards)
    return rows


async def get_rates(target_month: date, cards: list[str], today: date | None = None) -> tuple[dict[str, float], dict[str, Any]]:
    """
    Возвращает (ставки по категориям, сведения о калибровке).
    При <CALIBRATION_MIN_MONTHS месяцах — RETENTION_FALLBACK и source="fallback".
    """
    today = today or date.today()
    months = closed_months(target_month, today)
    cache = _cache_dir(cards)
    data: dict[str, dict] = {}
    fetched: list[str] = []
    for k in months:
        p = cache / f"{k}.json"
        if p.is_file():
            try:
                data[k] = json.loads(p.read_text(encoding="utf-8"))
                continue
            except Exception as e:
                log.warning("calibration cache read failed %s: %s", p, e)
        try:
            month = await _fetch_month(k, cards)
            if sum(int(v[0]) for v in month.values()) == 0:
                # пустой ответ за закрытый месяц — не данные, а сбой; в кэш не пишем
                log.error("calibration fetch for %s returned no cards, skipping", k)
                continue
            data[k] = month
            fetched.append(k)
            cache.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(data[k], ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except Exception as e:
            log.error("calibration fetch failed for %s: %s", k, e)

    agg: dict[str, list[int]] = {c: [0, 0] for c in calc.RECENCY_CATEGORIES}
    for k, d in data.items():
        for c, v in d.items():
            if c in agg:
                agg[c][0] += int(v[0]); agg[c][1] += int(v[1])

    keys = sorted(data.keys())
    label = ""
    if keys:
        y1, m1 = (int(x) for x in keys[0].split("-")); y2, m2 = (int(x) for x in keys[-1].split("-"))
        label = f"01.{m1:02d}.{y1} — {monthrange(y2, m2)[1]:02d}.{m2:02d}.{y2}"
    info: dict[str, Any] = {
        "months": keys,
        "label": label,
        "complete": len(data) == len(months),
        "requested": months,
        "fetched": fetched,
        "cards_total": sum(v[0] for v in agg.values()),
        "sample": {c: {"cards": v[0], "renewed": v[1]} for c, v in agg.items()},
    }
    if len(data) < calc.CALIBRATION_MIN_MONTHS:
        info["source"] = "fallback"
        log.warning("calibration: only %d months, using RETENTION_FALLBACK", len(data))
        return dict(calc.RETENTION_FALLBACK), info

    rates = {c: (v[1] / v[0] if v[0] else calc.RETENTION_FALLBACK[c]) for c, v in agg.items()}
    info["source"] = "calibrated"
    return rates, info


if __name__ == "__main__":  # прогрев кэша: python -m calibration [YYYY-MM]
    import asyncio
    import sys

    import settings_store

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    queries.set_mcp_url(os.environ.get("MCP_1C_URL", "https://mcp1c.hulk.fit/mcp/"))
    if len(sys.argv) > 1:
        y, m = (int(x) for x in sys.argv[1].split("-"))
        target = date(y, m, 1)
    else:
        target = date.today().replace(day=1)
    cfg = settings_store.load()
    rates, info = asyncio.run(get_rates(target, cfg["cards"]))
    print(f"{info['source']}: {len(info['months'])} из {len(info['requested'])} мес. ({', '.join(info['months'])}), "
          f"{info['cards_total']} карт, догружено {len(info['fetched'])}")
    for c, r in rates.items():
        print(f"  {c}: {r:.3f}  ({info['sample'][c]['renewed']}/{info['sample'][c]['cards']})")
