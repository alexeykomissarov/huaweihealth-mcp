"""MCP-сервер Huawei Health: только чтение (активность, сон, пульс, стресс, тренировки).

Переменные окружения:
  HUAWEI_TOKEN_FILE  файл пары токенов (по умолчанию /data/tokens.json), создаёт huawei-mcp-login
  HUAWEI_TZ          часовой пояс аккаунта для дат и времени (по умолчанию Europe/Moscow)
  HUAWEI_OWNER_HEIGHT  рост владельца (см) в профиле весов: какие взвешивания его (весами пользуется семья)
  HUAWEI_ENABLED_TOOLS  список инструментов через запятую (пусто — все); остальные не публикуются,
                        чтобы не занимать контекст модели
  MCP_HOST / MCP_PORT  адрес Streamable HTTP (0.0.0.0:8000, путь /mcp)
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import protocol as p
from . import timeline
from .client import AuthRequired, HuaweiClient, HuaweiError

TZ = ZoneInfo(os.getenv("HUAWEI_TZ", "Europe/Moscow"))
OWNER_HEIGHT = int(os.getenv("HUAWEI_OWNER_HEIGHT") or 0) or None
MAX_RANGE_DAYS = 366
WORKOUT_RANGE_DAYS = 62
STAT_WINDOW_DAYS = 30
MAX_OUTPUT_CHARS = 60_000
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

mcp = FastMCP(
    "Huawei Health",
    instructions=(
        "Read-only access to the user's Huawei Health data (the Health app's own cloud, synced from "
        "the Huawei scale, watch/band and phone). Dates are YYYY-MM-DD in the account's time zone."
    ),
    host=os.getenv("MCP_HOST", "0.0.0.0"),
    port=int(os.getenv("MCP_PORT", "8000")),
    stateless_http=True,
    json_response=True,
)

client = HuaweiClient(Path(os.getenv("HUAWEI_TOKEN_FILE", "/data/tokens.json")))


# ----------------------------------------------------------------------------- helpers

def clean(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {k: clean(v) for k, v in obj.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(obj, list):
        return [clean(v) for v in obj if v not in (None, "", [], {})]
    return obj


def dump(obj: Any) -> str:
    text = json.dumps(clean(obj), ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + f"... [обрезано: ответ {len(text)} символов, сузьте период]"
    return text


def date_range(start_date: str, end_date: str, max_days: int = MAX_RANGE_DAYS) -> tuple[date, date]:
    try:
        s, e = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except ValueError as exc:
        raise ValueError("Даты в формате YYYY-MM-DD") from exc
    if e < s:
        raise ValueError("end_date раньше start_date")
    if (e - s).days > max_days:
        raise ValueError(f"Диапазон не больше {max_days} дней")
    return s, e


async def guarded(coro):
    try:
        return await coro
    except AuthRequired as e:
        client.forget()
        raise RuntimeError(
            f"Huawei Health: требуется вход ({e}). Администратору: заново выполнить `huawei-mcp-login` в контейнере сервера."
        ) from e
    except HuaweiError as e:
        raise RuntimeError(str(e)) from e


# ----------------------------------------------------------------------------- tools

@mcp.tool(annotations=READ_ONLY)
async def get_daily_activity(start_date: str, end_date: str) -> str:
    """Daily activity totals per day: steps, distance, calories, active/walking minutes,
    active hours, moderate-to-high intensity minutes, step goal. Up to 366 days."""
    s, e = date_range(start_date, end_date)
    days: dict[str, dict] = {}
    for a, b in p.windows(s, e, STAT_WINDOW_DAYS):
        answer = await guarded(client.sports_stat(a, b))
        days.update(p.daily_activity(answer.get("sportStat") or []))
    rows = []
    for d in sorted(days):
        r = dict(days[d])
        r.pop("sport_type", None)
        goal = r.pop("step_goal", None)
        dist = r.pop("distance_m", None)
        r["distance_km"] = round(dist / 1000, 2) if dist else None
        # 0 в облаке = «нет данных» (например, дни до подключения устройства)
        r = {k: v for k, v in r.items() if k == "date" or v}
        if len(r) > 1:
            rows.append({**r, "step_goal": goal})
    return dump(rows) if rows else "За период нет данных активности"


@mcp.tool(annotations=READ_ONLY)
async def get_daily_health(start_date: str, end_date: str, metrics: list[str] | None = None) -> str:
    """Daily health metrics. metrics: any of "sleep", "heart_rate", "stress", "intensity" (default all).

    sleep: total/deep/light/REM/awake minutes, score, efficiency, latency, wake-ups, avg HR, HRV, SpO2,
    fell asleep / woke up time (a night belongs to the day of waking up);
    heart_rate: resting, min, max; stress: avg/min/max score; intensity: moderate-to-high minutes.
    Up to 366 days.
    """
    names = metrics or list(p.HEALTH_TYPES)
    bad = [m for m in names if m not in p.HEALTH_TYPES]
    if bad:
        raise ValueError(f"Неизвестные metrics: {bad}; доступны {list(p.HEALTH_TYPES)}")
    s, e = date_range(start_date, end_date)
    types = [p.HEALTH_TYPES[m] for m in names]
    days: dict[str, dict] = {}
    for a, b in p.windows(s, e, STAT_WINDOW_DAYS):
        answer = await guarded(client.health_stat(a, b, types))
        for d, fam in p.health_by_day(answer, TZ).items():
            days.setdefault(d, {}).update({k: v for k, v in fam.items() if k in names})
    rows = [{"date": d, **days[d]} for d in sorted(days) if days[d]]
    return dump(rows) if rows else "За период нет данных"


async def _timeline(day: str, kinds: tuple[str, ...], night: bool, page: int) -> str:
    start, _ = date_range(day, day)
    if page < 1:
        raise ValueError("page must be >= 1")
    bounds = timeline.window(start, TZ, night)
    result = {
        "timezone": str(TZ), "window_start": timeline.stamp(bounds[0], TZ),
        "window_end_exclusive": timeline.stamp(bounds[1], TZ), "page": page,
    }
    # The server may group sleep by wake date. Include both sides of midnight.
    first = p.day_int(start - timedelta(days=1))
    last = p.day_int(start + timedelta(days=1))
    page_size = 300
    more = False
    for kind in kinds:
        type_id = {"sleep": 9, "spo2": 16, "pulse": 7}[kind]
        payload = await guarded(client.health_data(first, last, type_id))
        data = timeline.series(payload, kind, bounds, TZ)
        intervals = data["intervals"]
        data["interval_count"] = len(intervals)
        data["intervals"] = intervals[(page - 1) * page_size:page * page_size]
        more |= len(intervals) > page * page_size
        result[kind] = data
    result["next_page"] = page + 1 if more else None
    # Keep empty lists and null continuation explicit. Never truncate a JSON row.
    return json.dumps(result, separators=(",", ":"), allow_nan=False)


@mcp.tool(annotations=READ_ONLY)
async def get_sleep_stages(date: str, page: int = 1) -> str:
    """TruSleep intervals for a local calendar day YYYY-MM-DD (midnight to midnight).
    Stages deep/light/rem/awake. Only adjacent identical stages are joined.
    ISO timestamps include UTC offsets. Follow next_page until null. Gaps are unknown."""
    return await _timeline(date, ("sleep",), False, page)


@mcp.tool(annotations=READ_ONLY)
async def get_heart_rate_series(date: str, page: int = 1, night: bool = False) -> str:
    """Dynamic heart rate in bpm. Calendar date or evening date for night=true.
    Follow next_page until null. Excludes resting heart rate summaries."""
    return await _timeline(date, ("pulse",), night, page)


@mcp.tool(annotations=READ_ONLY)
async def get_spo2_series(date: str, page: int = 1) -> str:
    """SpO2 averages (%) per measured interval on a local calendar day YYYY-MM-DD.
    ISO timestamps include UTC offsets. No interpolation. Follow next_page until null."""
    return await _timeline(date, ("spo2",), False, page)


@mcp.tool(annotations=READ_ONLY)
async def get_oscar_night(night_date: str, page: int = 1) -> str:
    """Huawei sleep stages and SpO2 for comparison with OSCAR, local noon on night_date
    (YYYY-MM-DD, evening date) to next noon. Includes naps. Match against actual OSCAR
    session times using UTC offsets and exclusive ends. No OSCAR data read here.
    Gaps are unknown. Each series has its own rows per page. Follow next_page until null."""
    return await _timeline(night_date, ("sleep", "spo2"), True, page)


@mcp.tool(annotations=READ_ONLY)
async def get_workouts(start_date: str, end_date: str, min_minutes: int = 3) -> str:
    """Workouts recorded by the Huawei device or phone (running, cycling, swimming, hill, stairs, other):
    start/end time, duration, distance, steps, calories — totals only, no heart rate or laps. Sessions shorter than min_minutes (default 3)
    are dropped — the phone records stairs/short walks as tiny sessions. Up to 62 days."""
    s, e = date_range(start_date, end_date, WORKOUT_RANGE_DAYS)
    records = await guarded(client.by_time(
        lambda a, b: client.sports_detail(a, b, p.SESSION_SPORT_TYPES),
        p.windows(s, e, p.BY_TIME_WINDOW_DAYS)))
    sessions = [x for x in p.sport_sessions(records, TZ) if x["duration_min"] >= max(min_minutes, 0)]
    for x in sessions:
        x.pop("device_code", None)
        x.pop("segments", None)
    return dump(sessions) if sessions else "За период тренировок нет"


@mcp.tool(annotations=READ_ONLY)
async def get_body_composition(start_date: str, end_date: str, detailed: bool = False,
                               all_people: bool = False) -> str:
    """Smart-scale measurements (Huawei Scale): weight, BMI, body fat % and kg, fat-free mass,
    skeletal muscle, water, protein, bone mass, visceral fat level, BMR, body age/score,
    waist-hip ratio, heart rate; plus the change over the period.

    detailed=true adds per-segment fat/muscle (arms, legs, trunk) and raw impedances.
    By default only the account owner's measurements; all_people=true also returns other family
    members' and unrecognized weigh-ins (each item has the scale profile: height, age, gender).
    Measurements without full_analysis were taken without the hand electrodes (weight only). Up to 366 days.
    """
    s, e = date_range(start_date, end_date)
    records = await guarded(client.by_time(
        lambda a, b: client.health_data(a, b, p.WEIGHT_TYPE), p.windows(s, e, p.BY_TIME_WINDOW_DAYS)))
    items = p.body_measurements(records, TZ, detailed=detailed,
                                owner_height=None if all_people else OWNER_HEIGHT,
                                include_unassigned=all_people)
    if not items:
        return "За период взвешиваний нет"
    if not all_people:
        for m in items:
            m.pop("profile", None)
    return dump({"measurements": items, "trend": p.body_trend(items) if not all_people else None})


@mcp.tool(annotations=READ_ONLY)
async def get_devices() -> str:
    """Huawei devices bound to the account (watch, band, scale, phone)."""
    answer = await guarded(client.bind_devices())
    data = {k: v for k, v in answer.items() if k not in ("resultCode", "resultDesc")}
    return dump(data) if clean(data) else "Привязанных устройств нет"


@mcp.tool(annotations=READ_ONLY)
async def get_login_status() -> str:
    """Whether the Huawei Health login is valid and how many days remain until a browser re-login is needed."""
    try:
        t = client.tokens
    except AuthRequired as e:
        return f"Входа нет: {e}. Администратору: `huawei-mcp-login`."
    days_left = int((t.refresh_expires_at - time.time()) // 86400)
    return dump({"logged_in": True, "region": t.region, "relogin_in_days": days_left,
                 "relogin_after": datetime.fromtimestamp(t.refresh_expires_at, TZ).date().isoformat()})


# ----------------------------------------------------------------------------- filter

def filter_tools(server: FastMCP, enabled: str | None) -> None:
    """Оставить только инструменты из списка через запятую; пустой список — все.
    Опечатка в имени — ошибка на старте, а не молча пропавший инструмент."""
    wanted = {n.strip() for n in (enabled or "").split(",") if n.strip()}
    if not wanted:
        return
    have = {t.name for t in server._tool_manager.list_tools()}
    unknown = wanted - have
    if unknown:
        raise SystemExit(f"HUAWEI_ENABLED_TOOLS: неизвестные инструменты {sorted(unknown)}; есть {sorted(have)}")
    for name in have - wanted:
        server.remove_tool(name)


filter_tools(mcp, os.getenv("HUAWEI_ENABLED_TOOLS"))


# ----------------------------------------------------------------------------- http

@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    # процесс жив; облако Huawei не дёргаем
    try:
        client.tokens
        return JSONResponse({"status": "ok", "auth": True})
    except AuthRequired:
        return JSONResponse({"status": "ok", "auth": False})


def main() -> None:
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
