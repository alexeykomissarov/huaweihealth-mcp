import json
from datetime import date
from zoneinfo import ZoneInfo

import pytest

from huawei_mcp import timeline as t, server

TZ = ZoneInfo("Europe/Berlin")
DAY = date(2026, 12, 25)
LO, HI = t.window(DAY, TZ, True)


def payload(*pts):
    return {"data": {"device": [{"samplePoints": list(pts)}]}}


def point(start, stage=None, value=97):
    return {"startTime": start, "endTime": start + 60000,
            "key": "PROFESSIONAL_SLEEP_" + stage if stage else "BLOOD_OXYGEN_SATURATION",
            "value": json.dumps({"avgSaturation": value})}


def test_gaps_duplicates_and_boundaries():
    raw = payload(point(LO + 60000, "DEEP"), point(LO, "DEEP"), point(LO, "DEEP"),
                  point(LO + 180000, "DEEP"), point(LO + 240000, "DREAM"),
                  point(HI, "WAKE"), point(LO - 60000, "WAKE"), point(LO, "BAD"))
    result = t.series(raw, "sleep", (LO, HI), TZ)
    assert result["sample_count"] == 4 and result["skipped"] == 1
    assert [r[2] for r in result["intervals"]] == ["deep", "deep", "rem"]
    assert result["intervals"][0][1] == t.stamp(LO + 120000, TZ)


def test_dst():
    for day, hours in [(date(2026, 3, 28), 23), (date(2026, 10, 24), 25)]:
        a, b = t.window(day, TZ, True)
        assert b - a == hours * 3600000
    assert t.stamp(a + 14 * 3600000, TZ).endswith("02:00:00+02:00")
    assert t.stamp(a + 15 * 3600000, TZ).endswith("02:00:00+01:00")


async def test_night_vs_calendar(monkeypatch):
    midnight = LO + 12 * 3600000

    async def fetch(a, b, type_id):
        assert (a, b) == (20261224, 20261226)
        if type_id == 9:
            return payload(point(midnight, "SHALLOW"), point(midnight + 60000, "WAKE"))
        assert type_id == 16
        return payload(point(midnight), point(midnight + 60000, value=0),
                       point(midnight + 120000, value=101), point(midnight + 180000, value=98))

    monkeypatch.setattr(server, "TZ", TZ)
    monkeypatch.setattr(server.client, "health_data", fetch)
    data = json.loads(await server.get_oscar_night(str(DAY)))
    assert [r[-1] for r in data["sleep"]["intervals"]] == ["light", "awake"]
    assert [r[-1] for r in data["spo2"]["intervals"]] == [97, 98]
    assert data["spo2"]["skipped"] == 2
    assert json.loads(await server.get_sleep_stages(str(DAY)))["sleep"]["intervals"] == []
    with pytest.raises(ValueError):
        await server.get_oscar_night(str(DAY), 0)


async def test_pagination(monkeypatch):
    async def fetch(*args):
        return payload(*(point(LO + i * 60000) for i in range(301)))
    monkeypatch.setattr(server, "TZ", TZ)
    monkeypatch.setattr(server.client, "health_data", fetch)
    first = json.loads(await server.get_spo2_series(str(DAY)))
    last = json.loads(await server.get_spo2_series(str(DAY), first["next_page"]))
    assert len(first["spo2"]["intervals"]) == 300
    assert len(last["spo2"]["intervals"]) == 1 and last["next_page"] is None


def test_dynamic_pulse_only():
    pts = payload({"key": "DATA_POINT_DYNAMIC_HEARTRATE", "value": "71.0",
                   "startTime": LO, "endTime": LO + 60000},
                  {"key": "DATA_POINT_NEW_REST_HEARTRATE", "value": "60.0",
                   "startTime": LO, "endTime": LO + 60000})
    assert t.points(pts, "pulse", (LO, HI)) == ([(LO, LO + 60000, 71)], 0)
