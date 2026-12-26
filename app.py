"""
Дашборд прогноза выручки Hulk Fit — FastAPI + Jinja2 SSR.

Маршруты:
  GET  /                  → прогноз на текущий или выбранный месяц
  GET  /forecast/         → то же (алиас для доступа через под-путь nginx)
  POST /api/kaiten-card   → создать/обновить карточку плана в Kaiten
  GET  /settings          → страница настроек отборов (сегменты 1С, подразделения)
  GET  /api/settings      → текущие настройки, кто вошёл, админ ли
  GET  /api/settings/options → списки сегментов и подразделений из 1С (только админ)
  POST /api/settings      → сохранить настройки (только админ)
  GET  /api/settings/log  → журнал изменений
  GET  /health            → проверка работоспособности

Параметры запроса:
  ?month=YYYY-MM → прогнозируемый месяц (по умолчанию — текущий)
"""

from __future__ import annotations
import asyncio
import logging
import re
import os
from calendar import monthrange
from datetime import date
from typing import Any, Optional
from urllib.parse import unquote

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from fastapi.templating import Jinja2Templates

import queries
import calculator as calc
import calibration
import ai_helpers as ai
import kaiten
import settings_store
import storage

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("app")

MCP_URL = os.environ.get("MCP_1C_URL", "https://mcp1c.hulk.fit/mcp/")
queries.set_mcp_url(MCP_URL)

app = FastAPI(title="Hulk Fit Forecast", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory="templates")
# Надписи кнопки и блока комментария — по той системе задач, куда уйдёт карточка
templates.env.globals["task_system"] = kaiten._system()["name"]

NBSP = "\u00a0"


def fmt_num(value: Any, digits: int = 0) -> str:
    """Число по дизайн-системе: разряды через неразрывный пробел, десятичная запятая."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    s = f"{v:,.{digits}f}"
    return s.replace(",", NBSP).replace(".", ",")


def fmt_period(month_key: str) -> str:
    """'2026-11' → '01.11.2026 — 30.11.2026'."""
    y, m = (int(x) for x in str(month_key).split("-")[:2])
    return f"01.{m:02d}.{y} — {monthrange(y, m)[1]:02d}.{m:02d}.{y}"


_DATE_RE = re.compile(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b")


def ru_text(text: Any) -> str:
    """Числа в тексте ИИ по дизайн-системе: разряды U+00A0, десятичная запятая,
    неразрывный пробел перед % и ₽. Даты ДД.ММ.ГГГГ не трогаются."""
    if not isinstance(text, str):
        return text
    dates: list[str] = []
    t = _DATE_RE.sub(lambda m: dates.append(m.group(0)) or f"\x00{len(dates) - 1}\x00", text)
    t = re.sub(r"(?<=\d) (?=\d{3}\b)", NBSP, t)
    t = re.sub(r"(?<=\d)\.(?=\d)", ",", t)
    t = re.sub(r"(?<=\d) ?(%|₽)", NBSP + r"\1", t)
    return re.sub(r"\x00(\d+)\x00", lambda m: dates[int(m.group(1))], t)


templates.env.filters["num"] = fmt_num
templates.env.filters["rutext"] = ru_text
templates.env.filters["period"] = fmt_period

# Логотипы дизайн-системы (assets/logo-lockup-*.png, ужаты до 120 px) — отдаёт сам сервис,
# nginx срезает префикс: /forecast/static/<имя> → /static/<имя>
_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_STATIC_FILES = {"logo-lockup-white.png", "logo-lockup-dark.png"}


@app.get("/static/{name}")
@app.get("/forecast/static/{name}")
async def static_file(name: str):
    if name not in _STATIC_FILES:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return FileResponse(os.path.join(_STATIC_DIR, name), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


def _parse_month(month_str: str | None) -> date:
    today = date.today()
    if month_str:
        try:
            parts = month_str.split("-")
            y, m = int(parts[0]), int(parts[1])
            if 2020 <= y <= 2030 and 1 <= m <= 12:
                return date(y, m, 1)
        except Exception:
            pass
    return date(today.year, today.month, 1)


def _label(month_key: str) -> str:
    y, m = (int(x) for x in month_key.split("-"))
    return f"{calc.MONTH_NAMES_RU[m]} {y}"


def _month_options(current: date) -> list[dict]:
    """Архивные месяцы (есть снимок) + текущий + два вперёд."""
    today = date.today()
    keys: list[str] = []

    for key in storage.list_months():
        if storage.is_past(key, today):
            keys.append(key)

    for delta in range(3):
        m = today.month + delta
        y = today.year
        if m > 12:
            m -= 12; y += 1
        key = date(y, m, 1).strftime("%Y-%m")
        if key not in keys:
            keys.append(key)

    current_key = current.strftime("%Y-%m")
    if current_key not in keys:
        keys.append(current_key)

    keys.sort()
    return [
        {
            "value": k,
            "label": _label(k) + (" · архив" if storage.is_past(k, today) else ""),
            "selected": k == current_key,
        }
        for k in keys
    ]


# ── Факт по отделам за завершённый месяц ─────────────────────────────────────

async def _fetch_fact(month_key: str, dept_cards: str) -> dict[str, Any]:
    y, m = (int(x) for x in month_key.split("-"))
    start = date(y, m, 1)
    end = date(y, m, monthrange(y, m)[1])

    rows = await queries.get_sales_by_dept(start, end)

    cards = 0.0
    depts: dict[str, float] = {}
    for row in rows:
        rm = row.get("month")
        if not rm or rm.year != y or rm.month != m:
            continue
        dept = row.get("dept") or "—"
        value = (row.get("revenue") or 0) / 1000
        if dept == dept_cards:
            cards += value
        else:
            depts[dept] = depts.get(dept, 0.0) + value

    total = cards + sum(depts.values())
    return {
        "cards_total_k": round(cards, 1),
        "depts": {k: round(v, 1) for k, v in depts.items()},
        "total_k": round(total, 1),
    }


# ── Простой in-memory кэш (10 мин) ───────────────────────────────────────────
_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 600  # секунд


def _cache_get(key: str) -> Any | None:
    import time
    if key in _cache:
        ts, val = _cache[key]
        if time.time() - ts < _CACHE_TTL:
            return val
        del _cache[key]
    return None


def _cache_set(key: str, val: Any) -> None:
    import time
    _cache[key] = (time.time(), val)


# ── Сборка контекста прогноза (используется страницей и API Kaiten) ──────────

async def _build_context(target_month: date, refresh: bool = False) -> dict[str, Any]:
    """Возвращает ctx для шаблона. Бросает исключение при отказе 1С или неприменимых настройках."""
    cfg = settings_store.load()
    # Отборы входят в ключ: после смены настроек старый расчёт не подхватывается
    cache_key = f"forecast:{settings_store.fingerprint(cfg)}:{target_month.strftime('%Y-%m')}"
    dept_cards, dept_fitness = cfg["dept_cards"], cfg["dept_fitness"]

    if not refresh:
        cached = _cache_get(cache_key)
        if cached:
            log.info("Cache hit: %s", cache_key)
            return cached
    else:
        log.info("Force refresh: %s", cache_key)
        _cache.pop(cache_key, None)

    log.info("Building forecast for %s", target_month)

    # Параллельные запросы к 1С (5 штук), затем ставки продления из калибровки (кэш/seed, при
    # нехватке — помесячные запросы Q_STRUCT)
    base, types_history, sales, pt_rows, pt_consumption = await queries.fetch_all(target_month, cfg)
    rates, calibration_info = await calibration.get_rates(target_month, cfg["cards"])

    m = target_month.month
    month_name = calc.MONTH_NAMES_RU[m]

    # Расчёт без ИИ-пояснений — они только комментируют числа, не меняют их
    prelim = calc.build_forecast(
        target_month=target_month,
        base=base,
        rates=rates,
        calibration=calibration_info,
        types_history=types_history,
        sales=sales,
        pt_rows=pt_rows,
        ai_results={},
        pt_consumption=pt_consumption,
        dept_cards=dept_cards,
        dept_fitness=dept_fitness,
    )

    # AI-анализ (синхронный, не блокирует основной поток надолго — ~3-5 сек)
    ai_results = await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: ai.run_ai_analysis(
            comp_a_data=prelim["comp_a"],
            comp_b_data=prelim["comp_b"],
            comp_c_k=prelim["comp_c"]["revenue_k"],
            depts=prelim["depts"],
            pt=prelim["pt"],
            month=m,
            month_name=month_name,
            total_k=prelim["total_k"],
            dept_fitness=dept_fitness,
        )
    )

    forecast_data = dict(prelim)
    forecast_data["comp_a"] = {**prelim["comp_a"], "retention_note": ai_results.get("retention_note")}
    forecast_data["risks"] = ai_results.get("risks")
    forecast_data["ai_comment"] = ai_results.get("comment")
    forecast_data["settings"] = {k: cfg[k] for k in settings_store.KINDS} | {"source": cfg["source"]}

    month_key = target_month.strftime("%Y-%m")

    # Снимок: сохраняем первый успешный расчёт месяца, дальше не трогаем.
    # Неполная калибровка ставок (сбой части Q_STRUCT) снимок не замораживает — ждём полной.
    if forecast_data.get("other_total_k", 0) > 0 and calibration_info.get("complete"):
        storage.save_if_absent(month_key, forecast_data)
    elif not calibration_info.get("complete"):
        log.warning("Snapshot for %s not saved: calibration incomplete (%s of %s months)",
                    month_key, len(calibration_info.get("months", [])), len(calibration_info.get("requested", [])))

    ctx = {
        "forecast": forecast_data,
        "month_options": _month_options(target_month),
        "current_month": month_key,
        "is_archive": False,
        "saved_at": None,
    }

    # Не кешируем если отделы пустые (Q3 упал, services=0)
    if forecast_data.get("other_total_k", 0) > 0:
        _cache_set(cache_key, ctx)

    return ctx


# ── Архивный контекст (из снимка, без обращения к 1С за прогнозом) ───────────

def _fact_rows(forecast: dict[str, Any], fact: dict[str, Any]) -> list[dict]:
    rows: list[dict] = []

    def add(name: str, plan: float, actual: float) -> None:
        delta = (actual - plan) / plan * 100 if plan else None
        rows.append({
            "name": name,
            "plan": round(plan, 1),
            "fact": round(actual, 1),
            "delta": round(delta, 1) if delta is not None else None,
        })

    add("Клубные карты", forecast.get("cards_total_k", 0), fact.get("cards_total_k", 0))

    plan_depts: dict[str, float] = forecast.get("depts", {}) or {}
    fact_depts: dict[str, float] = fact.get("depts", {}) or {}
    for name in list(plan_depts) + [d for d in fact_depts if d not in plan_depts]:
        add(name, plan_depts.get(name, 0), fact_depts.get(name, 0))

    add("Итого", forecast.get("total_k", 0), fact.get("total_k", 0))
    return rows


async def _archive_context(month_key: str) -> dict[str, Any] | None:
    data = storage.load(month_key)
    if not data:
        return None

    forecast = dict(data["forecast"])
    fact = data.get("fact")
    final = storage.fact_is_final(month_key)
    preliminary = False
    # Факт без отметки времени записан до 02.12.2026 версией, которая снимала его 1–3-го числа,
    # то есть с бронями: перечитываем и при окончательности перезаписываем.
    legacy = bool(fact) and not data.get("fact_saved_at")

    # До FACT_FINAL_DAY следующего месяца факт в снимок не пишется: в 1С ещё висят
    # продажи без оплаты (брони), их снимают на 8-е сутки, и факт карт потом снижается.
    # Показываем свежий факт из 1С с пометкой «предварительно»; сохранённый ранее факт в этот период не доверяем.
    if not final or not fact or legacy:
        cache_key = f"fact:{month_key}:{int(final)}"
        fetched = _cache_get(cache_key)
        if fetched is None:
            try:
                fetched = await _fetch_fact(month_key, settings_store.load()["dept_cards"])
                if fetched.get("total_k", 0) > 0:
                    _cache_set(cache_key, fetched)
                else:
                    fetched = None
            except Exception as e:
                fetched = None
                log.warning("Факт за %s не получен: %s", month_key, e)
        if fetched:
            fact = fetched
            if final:
                storage.save_fact(month_key, fetched)
            else:
                preliminary = True
        elif fact:
            preliminary = True  # 1С не ответила: показываем старый факт (с бронями), но с пометкой

    if fact:
        forecast["fact_rows"] = _fact_rows(forecast, fact)
        forecast["fact_total_k"] = fact.get("total_k", 0)
        forecast["fact_preliminary"] = preliminary
        if not final:
            forecast["fact_final_date"] = storage.fact_final_date(month_key).strftime("%d.%m.%Y")

    y, m = (int(x) for x in month_key.split("-"))
    return {
        "forecast": forecast,
        "month_options": _month_options(date(y, m, 1)),
        "current_month": month_key,
        "is_archive": True,
        "saved_at": data.get("saved_at"),
    }


# ── Основной маршрут ──────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def forecast_page(
    request: Request,
    month: str | None = Query(default=None, description="YYYY-MM"),
    refresh: int = Query(default=0, description="1 = сбросить кэш"),
):
    target_month = _parse_month(month)
    month_key = target_month.strftime("%Y-%m")

    # Прошлый месяц — только сохранённый снимок, пересчёта нет
    if storage.is_past(month_key):
        ctx = await _archive_context(month_key)
        if ctx is None:
            return HTMLResponse(
                content=_error_page(
                    f"Снимок прогноза за {_label(month_key)} не сохранён — "
                    f"этот месяц не рассчитывался, пока работало сохранение."
                ),
                status_code=404,
            )
        return templates.TemplateResponse("forecast.html", {"request": request, **ctx})

    try:
        ctx = await _build_context(target_month, refresh=bool(refresh))
    except queries.SettingsError as e:
        log.error("Settings not applicable: %s", e)
        return HTMLResponse(content=_error_page(str(e), settings_link=True), status_code=503)
    except Exception as e:
        log.error("1C data fetch failed: %s", e)
        return HTMLResponse(
            content=_error_page(f"Ошибка получения данных из 1С: {e}"),
            status_code=503,
        )

    # Список месяцев строим при рендере: кэш ctx не должен «замораживать» архив
    ctx = {**ctx, "month_options": _month_options(target_month)}

    return templates.TemplateResponse("forecast.html", {"request": request, **ctx})


@app.get("/forecast/", response_class=HTMLResponse)
async def forecast_page_prefixed(
    request: Request,
    month: str | None = Query(default=None, description="YYYY-MM"),
    refresh: int = Query(default=0, description="1 = сбросить кэш"),
):
    return await forecast_page(request, month, refresh)


# ── Публикация плана в Kaiten ────────────────────────────────────────────────

@app.get("/api/kaiten-card")
async def get_kaiten_card(month: str | None = Query(default=None, description="YYYY-MM")):
    """Есть ли уже карточка плана на этот месяц — для ссылки на дашборде."""
    target_month = _parse_month(month)
    result = await kaiten.find(target_month.strftime("%Y-%m"))
    return JSONResponse(result)


@app.post("/api/kaiten-card")
async def create_kaiten_card(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    target_month = _parse_month(body.get("month"))

    try:
        uplift = float(body.get("uplift_pct") or 0)
    except (TypeError, ValueError):
        uplift = 0.0
    uplift = max(-50.0, min(100.0, uplift))

    month_key = target_month.strftime("%Y-%m")

    if storage.is_past(month_key):
        ctx = await _archive_context(month_key)
        if ctx is None:
            return JSONResponse(
                {"ok": False, "error": f"Снимок за {_label(month_key)} не сохранён"},
                status_code=404,
            )
    else:
        try:
            ctx = await _build_context(target_month)
        except queries.SettingsError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
        except Exception as e:
            log.error("Kaiten card: 1C fetch failed: %s", e)
            return JSONResponse({"ok": False, "error": f"Нет данных из 1С: {e}"}, status_code=503)

    result = await kaiten.publish(ctx["forecast"], uplift_pct=uplift)
    return JSONResponse(result, status_code=200 if result.get("ok") else 502)


# ── Настройки отборов (сегменты 1С и подразделения) ─────────────────────────
# Кто вошёл — заголовки hulkfit-auth через nginx (location /forecast/ ставит их
# безусловно, значения из браузера не доходят). Логин в percent-кодировке.
# Нет заголовков — не админ (fail-closed). По образцу дашборда операционки.
def portal_user(request: Request) -> dict:
    raw = request.headers.get("x-auth-user") or ""
    user = unquote(raw).strip() if raw else ""
    is_admin = request.headers.get("x-auth-admin") == "1" and bool(user)
    return {"user": user or None, "is_admin": is_admin}


def _client_ip(request: Request) -> Optional[str]:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else None)


_OPTIONS_TTL = 300
_options_cache: dict[str, Any] = {}


async def _options(force: bool = False) -> dict:
    import time
    hit = _options_cache.get("v")
    if hit and not force and time.time() - hit[0] < _OPTIONS_TTL:
        return hit[1]
    segments, depts = await asyncio.gather(queries.list_segments(), queries.list_departments())
    val = {"segments": segments, "departments": depts}
    _options_cache["v"] = (time.time(), val)
    return val


@app.get("/settings", response_class=HTMLResponse)
@app.get("/forecast/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    return templates.TemplateResponse("settings.html", {
        "request": request,
        "labels": settings_store.LABELS,
        **portal_user(request),
    })


@app.get("/api/settings")
async def get_settings_api(request: Request):
    return {"settings": settings_store.load(), "defaults": settings_store.DEFAULTS,
            "labels": settings_store.LABELS, **portal_user(request)}


@app.get("/api/settings/options")
async def settings_options_api(request: Request):
    if not portal_user(request)["is_admin"]:
        raise HTTPException(403, "Списки 1С нужны только администратору портала")
    try:
        return await _options()
    except Exception as exc:
        log.warning("settings options: %s", exc)
        raise HTTPException(502, f"Не удалось получить списки из 1С: {exc}")


class SettingsBody(BaseModel):
    cards: list[str]
    pt: list[str]
    dept_cards: str
    dept_fitness: str


@app.post("/api/settings")
async def save_settings_api(body: SettingsBody, request: Request):
    me = portal_user(request)
    if not me["is_admin"]:
        raise HTTPException(403, "Менять настройки может только администратор портала")
    try:
        opts = await _options(force=True)   # проверяем по свежему списку 1С
    except Exception as exc:
        raise HTTPException(502, f"Не удалось проверить выбор в 1С: {exc}")
    segs = {s["name"]: s for s in opts["segments"]}
    errors = []
    for kind, names in (("cards", body.cards), ("pt", body.pt)):
        if not names:
            errors.append(f"«{settings_store.LABELS[kind]}»: выберите хотя бы один сегмент")
        for n in names:
            seg = segs.get(n)
            if seg is None:
                errors.append(f"сегмента «{n}» нет в 1С")
            elif seg["dups"] > 1:
                errors.append(f"в 1С {seg['dups']} сегмента с именем «{n}» — выберите другой или переименуйте в 1С")
            elif kind == "cards" and seg["cards"] == 0:
                errors.append(f"в сегменте «{n}» нет клубных карт (членств)")
    for kind in settings_store.DEPT_KINDS:
        if getattr(body, kind) not in opts["departments"]:
            errors.append(f"подразделения «{getattr(body, kind)}» нет в 1С")
    if body.dept_cards == body.dept_fitness:
        errors.append("подразделения карт и фитнес-услуг должны различаться")
    if errors:
        raise HTTPException(400, "; ".join(errors))
    saved = settings_store.save(body.model_dump(), me["user"], _client_ip(request))
    _cache.clear()
    log.info("settings changed by %s: %s", me["user"], {k: saved[k] for k in settings_store.KINDS})
    return {"ok": True, "settings": saved}


@app.get("/api/settings/log")
async def settings_log_api(request: Request, limit: int = 50):
    rows = settings_store.read_log(max(1, min(limit, 500)))
    if not portal_user(request)["is_admin"]:
        rows = [{k: v for k, v in r.items() if k != "ip"} for r in rows]   # IP — только админу
    return {"rows": rows}


@app.get("/health")
async def health():
    return JSONResponse({"ok": True, "service": "hulkfit-forecast"})


def _error_page(msg: str, settings_link: bool = False) -> str:
    """Страница ошибки в общем шаблоне (шапка с логотипом, футер); текст экранирует Jinja."""
    return templates.get_template("error.html").render(message=msg, settings_link=settings_link, nav="")
