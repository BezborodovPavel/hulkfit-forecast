"""
Публикация плана выручки карточкой в Kaiten.

Доска: 653513 «Задачи Ольги» (пространство 278576)
Колонка: 2355695 «Очередь»
Ответственный: 510026 Ольга Устюгова

Логика: если карточка с тем же заголовком уже есть на доске — обновляем описание,
иначе создаём новую.
"""

from __future__ import annotations

import logging
import os
from calendar import monthrange
from datetime import date
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("kaiten")

API_URL = os.environ.get("KAITEN_API_URL", "https://hulk.kaiten.ru/api/latest").rstrip("/")
API_TOKEN = os.environ.get("KAITEN_API_TOKEN", "")

BOARD_ID = int(os.environ.get("KAITEN_FORECAST_BOARD_ID", 653513))
COLUMN_ID = int(os.environ.get("KAITEN_FORECAST_COLUMN_ID", 2355695))
OWNER_ID = int(os.environ.get("KAITEN_FORECAST_OWNER_ID", 510026))

CARD_BASE_URL = "https://hulk.kaiten.ru"


def _system() -> dict[str, str]:
    """Куда писать. Задана любая из HULTASK_* — нужны обе и Kaiten не подставляется."""
    base = os.environ.get("HULTASK_BASE_URL", "").strip().rstrip("/")
    token = os.environ.get("HULTASK_TOKEN", "").strip()
    if not base and not token:
        return {"name": "Kaiten", "api": API_URL, "token": API_TOKEN, "link": CARD_BASE_URL,
                "need": "KAITEN_API_TOKEN не задан в .env"}
    parts = urlsplit(base)
    local = parts.hostname in ("127.0.0.1", "localhost")
    if not token or not parts.hostname or parts.path or "kaiten" in parts.hostname \
            or parts.scheme != "https" and not (local and parts.scheme == "http"):
        return {"name": "Hultask", "api": "", "token": "", "link": "",
                "need": "нужны обе настройки: HULTASK_BASE_URL (https://… без пути) и HULTASK_TOKEN"}
    link = os.environ.get("HULTASK_LINK_URL", "").strip().rstrip("/") or base
    return {"name": "Hultask", "api": f"{base}/api/latest", "token": token, "link": f"{link}/cards", "need": ""}
DASHBOARD_URL = "https://dashboard.hulk.fit"



def _fmt(v: float) -> str:
    """1657.4 → '1 657'"""
    return f"{round(v):,}".replace(",", " ")


def title_for_month(target_month: str) -> str:
    """'2026-08' → 'План выручки — Август 2026'"""
    from calculator import MONTH_NAMES_RU
    y, m = (int(x) for x in target_month.split("-"))
    return f"План выручки — {MONTH_NAMES_RU[m]} {y}"


def build_title(forecast: dict[str, Any]) -> str:
    return f"План выручки — {forecast['target_month_display']}"


def build_description(forecast: dict[str, Any], uplift_pct: float = 0.0) -> str:
    """Тело карточки: план по направлениям и отделам."""
    k = 1 + uplift_pct / 100.0

    rows: list[tuple[str, float]] = [(forecast.get("dept_cards") or "Клубные карты", forecast["cards_total_k"] * k)]

    # Фитнес-услуги (подразделение из настроек) первыми, прочие — по убыванию плана
    depts: dict[str, float] = forecast.get("depts", {}) or {}
    fitness = forecast.get("dept_fitness") or "Фитнес-услуги"
    for name in sorted(depts, key=lambda n: (n != fitness, -depts[n])):
        rows.append((name, depts[name] * k))

    total = sum(v for _, v in rows)

    lines = [
        f"**План на {forecast['target_month_display']}**",
        "",
        f"Итого: **{_fmt(total)} тыс. ₽**",
        "",
        "| Направление | План, тыс. ₽ |",
        "| --- | ---: |",
    ]
    for name, value in rows:
        lines.append(f"| {name} | {_fmt(value)} |")
    lines.append(f"| **Итого** | **{_fmt(total)}** |")

    lines += [
        "",
        "---",
        "",
        "**Из чего складываются клубные карты**",
        "",
        f"- Продления: {_fmt(forecast['comp_a']['revenue_k'] * k)} тыс. ₽ "
        f"({forecast['comp_a']['total_renewals']} чел. из {forecast['comp_a']['total_expiring']} истекающих, "
        f"retention {forecast['comp_a']['renewal_rate'] * 100:.1f}%)",
        f"- Реактивация: {_fmt(forecast['comp_b']['revenue_k'] * k)} тыс. ₽ "
        f"({round(forecast['comp_b']['total_returns'])} чел.)",
        f"- Новые клиенты: {_fmt(forecast['comp_c']['revenue_k'] * k)} тыс. ₽",
    ] + ([f"- Прочие карты вне сегмента: {_fmt(forecast['other_cards']['revenue_k'] * k)} тыс. ₽"]
         if forecast.get("other_cards", {}).get("revenue_k", 0) > 0 else []) + [
        "",
    ]

    if uplift_pct:
        lines.append(
            f"> Цифры содержат надбавку **+{uplift_pct:g}%** к базовому прогнозу модели."
        )
        lines.append("")

    lines += [
        f"_Источник: [дашборд прогноза]({DASHBOARD_URL}/forecast/?month={forecast['target_month']})"
        f" · расчёт {forecast['computed_at']}_",
    ]

    return "\n".join(lines)


def _due_date(target_month: str) -> str:
    y, m = (int(x) for x in target_month.split("-"))
    last = monthrange(y, m)[1]
    return f"{date(y, m, last).isoformat()}T18:00:00.000Z"


def _headers(system: dict[str, str]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {system['token']}",
        "Content-Type": "application/json",
    }


async def _owner_error(client: httpx.AsyncClient, system: dict[str, str]) -> str:
    """Hultask не примет отключённого владельца: причина отказа или пустая строка."""
    u = await client.get(f"{system['api']}/users/{OWNER_ID}", headers=_headers(system))
    if u.status_code == 200 and u.json().get("activated"):
        return ""
    return (f"владелец карточки {OWNER_ID} в Hultask отключён или не виден. "
            "Задайте действующего в KAITEN_FORECAST_OWNER_ID.")


async def _find_card_id(client: httpx.AsyncClient, title: str) -> int | None:
    """Ищет активную карточку с точно таким заголовком на доске."""
    system = _system()
    # Обе системы отдают не больше 100 за раз: листаем, пока страница полная.
    for page in range(50):
        r = await client.get(
            f"{system['api']}/cards",
            headers=_headers(system),
            params={"board_id": BOARD_ID, "condition": 1, "limit": 100, "offset": page * 100},
        )
        r.raise_for_status()
        cards = r.json() or []
        for card in cards:
            if (card.get("title") or "").strip() == title:
                return card.get("id")
        if len(cards) < 100:
            break
    return None


async def find(target_month: str) -> dict[str, Any]:
    """Проверяет, есть ли уже карточка плана на месяц. {ok, exists, id, url, title}."""
    title = title_for_month(target_month)
    system = _system()
    if not system["token"]:
        return {"ok": False, "exists": False, "error": system["need"]}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            card_id = await _find_card_id(client, title)
    except Exception as e:
        log.warning("Kaiten: проверка карточки не удалась: %s", e)
        return {"ok": False, "exists": False, "error": str(e)}

    if not card_id:
        return {"ok": True, "exists": False, "title": title}
    return {
        "ok": True,
        "exists": True,
        "id": card_id,
        "url": f"{system['link']}/{card_id}",
        "title": title,
    }


async def publish(forecast: dict[str, Any], uplift_pct: float = 0.0) -> dict[str, Any]:
    """Создаёт или обновляет карточку плана. Возвращает {ok, id, url, updated}."""
    system = _system()
    if not system["token"]:
        return {"ok": False, "error": system["need"]}

    title = build_title(forecast)
    description = build_description(forecast, uplift_pct)

    async with httpx.AsyncClient(timeout=20.0) as client:
        if system["name"] == "Hultask":
            try:
                refusal = await _owner_error(client, system)
            except Exception as e:
                refusal = f"не удалось проверить владельца карточки ({e})"
            if refusal:
                log.error("Hultask: %s", refusal)
                return {"ok": False, "error": f"Hultask: {refusal}"}

        # 1. Ищем существующую карточку с тем же заголовком на доске. Не смогли поискать —
        # не создаём: иначе при сбое на доске появится вторая карточка месяца.
        try:
            existing_id = await _find_card_id(client, title)
        except Exception as e:
            log.error("%s: поиск существующей карточки не удался: %s", system["name"], e)
            return {"ok": False, "error": f"{system['name']}: не удалось проверить, есть ли карточка, "
                                          f"поэтому новая не создана ({e})"}

        payload: dict[str, Any] = {
            "title": title,
            "description": description,
            "owner_id": OWNER_ID,
            "due_date": _due_date(forecast["target_month"]),
        }

        try:
            if existing_id:
                r = await client.patch(
                    f"{system['api']}/cards/{existing_id}",
                    headers=_headers(system),
                    json={"description": description, "due_date": payload["due_date"]},
                )
                r.raise_for_status()
                card_id = existing_id
                updated = True
            else:
                r = await client.post(
                    f"{system['api']}/cards",
                    headers=_headers(system),
                    json={**payload, "board_id": BOARD_ID, "column_id": COLUMN_ID},
                )
                r.raise_for_status()
                card_id = (r.json() or {}).get("id")
                updated = False
        except httpx.HTTPStatusError as e:
            log.error("Kaiten API %s: %s", e.response.status_code, e.response.text[:400])
            return {"ok": False, "error": f"{system['name']} API {e.response.status_code}: {e.response.text[:200]}"}
        except Exception as e:
            log.error("Kaiten API error: %s", e)
            return {"ok": False, "error": str(e)}

    return {
        "ok": True,
        "id": card_id,
        "url": f"{system['link']}/{card_id}",
        "updated": updated,
        "title": title,
    }


async def probe(expect: str = "") -> int:
    """Проверка перед переключением: `python kaiten.py [--expect-hultask]`. Карточек не создаёт;
    в Hultask проверяет право записи, отправляя одной карточке её же название."""
    system = _system()
    print(f"система задач: {system['name']} {system['api']}")
    if expect and system["name"] != expect:
        print("ВНИМАНИЕ: HULTASK_BASE_URL и HULTASK_TOKEN не заданы — пишет в Kaiten.")
        return 1
    if not system["token"]:
        print(f"ошибка: {system['need']}")
        return 1
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            me = await client.get(f"{system['api']}/users/current", headers=_headers(system))
            me.raise_for_status()
            print(f"токен пользователя: {me.json().get('id')} {me.json().get('full_name')}")
            r = await client.get(f"{system['api']}/cards", headers=_headers(system),
                                 params={"board_id": BOARD_ID, "condition": 1, "limit": 1})
            r.raise_for_status()
            cards = r.json()
            print(f"доска {BOARD_ID}: читается, колонка {COLUMN_ID}, владелец карточки {OWNER_ID}")
            if system["name"] == "Hultask":
                refusal = await _owner_error(client, system)
                if refusal:
                    print(f"ошибка: {refusal}")
                    return 1
                if not cards:
                    print("право записи: не проверено, на доске нет карточек")
                    return 1
                w = await client.patch(f"{system['api']}/cards/{cards[0]['id']}", headers=_headers(system),
                                       json={"title": cards[0]["title"]})
                w.raise_for_status()
                print("право записи: есть")
    except httpx.HTTPError as e:
        print(f"ошибка: {e}")
        return 1
    return 0


if __name__ == "__main__":
    import asyncio
    import sys

    sys.exit(asyncio.run(probe("Hultask" if "--expect-hultask" in sys.argv else "")))
