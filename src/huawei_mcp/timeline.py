"""Huawei Health detail samples. All internal comparisons use epoch milliseconds."""
import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

STAGES = {
    "PROFESSIONAL_SLEEP_DEEP": "deep",
    "PROFESSIONAL_SLEEP_SHALLOW": "light",
    "PROFESSIONAL_SLEEP_DREAM": "rem",
    "PROFESSIONAL_SLEEP_WAKE": "awake",
}


def window(day: date, tz: ZoneInfo, night: bool):
    boundary = time(12 if night else 0)
    start = datetime.combine(day, boundary, tz)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def stamp(ms: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ms / 1000, tz).isoformat()


def points(payload: dict, kind: str, bounds: tuple[int, int]):
    """Drop exact duplicates and invalid values, never fill missing samples."""
    lo, hi = bounds
    samples = set()
    skipped = 0
    for records in (payload.get("data") or {}).values():
        for record in records or []:
            for point in record.get("samplePoints") or []:
                try:
                    start, end = int(point["startTime"]), int(point["endTime"])
                    if end <= start:
                        raise ValueError
                    if end <= lo or start >= hi:
                        continue
                    if kind == "sleep":
                        value = STAGES[point["key"]]
                    elif kind == "pulse":
                        if point["key"] != "DATA_POINT_DYNAMIC_HEARTRATE":
                            continue
                        value = float(point["value"])
                        if not 0 < value < 300:
                            raise ValueError
                    else:
                        if point["key"] != "BLOOD_OXYGEN_SATURATION":
                            raise ValueError
                        data = point["value"]
                        if isinstance(data, str):
                            data = json.loads(data)
                        value = float(data["avgSaturation"])
                        if not 0 < value <= 100:
                            raise ValueError
                except (KeyError, ValueError, TypeError, OverflowError):
                    skipped += 1
                    continue
                samples.add((max(lo, start), min(hi, end), value))
    return sorted(samples), skipped


def series(payload: dict, kind: str, bounds: tuple[int, int], tz: ZoneInfo) -> dict:
    samples, skipped = points(payload, kind, bounds)
    rows = []
    overlaps = 0
    last_end = None
    for start, end, value in samples:
        if last_end is not None and start < last_end:
            overlaps += 1
        last_end = max(last_end or end, end)
        if kind == "sleep" and rows and rows[-1][1:] == [start, value]:
            rows[-1][1] = end
        else:
            rows.append([start, end, value])
    return {
        "sample_count": len(samples),
        "skipped": skipped,
        "overlaps": overlaps,
        "columns": ["start", "end_exclusive", {"sleep": "stage", "spo2": "avg_spo2_pct", "pulse": "bpm"}[kind]],
        "intervals": [[stamp(a, tz), stamp(b, tz), v] for a, b, v in rows],
    }
