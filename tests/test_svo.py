"""Парсер табло SVO на боевой фикстуре (рейс SU2128, вылет)."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from flight_bot.sources import svo

FIXTURE = Path(__file__).parent / "fixtures" / "svo_su2128.json"


def _payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_parse_finds_flight_and_route():
    snaps = svo.parse(_payload(), "SU2128", "departure")
    assert snaps, "рейс должен найтись в фикстуре"
    for s in snaps:
        assert s.flight == "SU2128"
        assert s.direction == "departure"
        assert s.origin_iata == "SVO"      # вылет из Шереметьево
        assert s.dest_iata                 # встречный аэропорт заполнен
        assert s.source == "svo.aero"
        assert s.key                       # стабильный id для сопоставления опросов


def test_parse_maps_times_and_terminal():
    s = svo.parse(_payload(), "SU2128", "departure")[0]
    assert s.departure.plan, "плановое время вылета из SVO должно быть"
    assert s.airline == "Аэрофлот"
    assert s.terminal                       # у SU2128 в фикстуре терминал 'C'


def test_parse_maps_checkin_boarding_and_belt_fields():
    snaps = svo.parse(_payload(), "SU2128", "departure")
    # У будущих дат табло уже держит плановое окно регистрации.
    assert any(s.checkin.start_plan for s in snaps)
    for s in snaps:
        assert isinstance(s.checkin.desks, str)
        assert isinstance(s.boarding.start_min, str)
        assert isinstance(s.baggage_belt, str)


def _multi_stop_item():
    # GF013: SVO → TBS (посадка) → BAH (конечная). Табло кладёт цепочку в mar2…mar5.
    return {"co": {"code": "GF", "name": "Gulf Air"}, "flt": "013",
            "dat": "2026-09-06T00:00:00+03:00", "i_id": "7",
            "mar1": {"iata": "SVO", "city": "Москва"},
            "mar2": {"iata": "TBS", "city": "Тбилиси"},
            "mar3": {"iata": "BAH", "city": "Бахрейн"},
            "mar4": {}, "mar5": None}


def test_parse_multi_stop_departure_uses_final_destination():
    s = svo.parse({"items": [_multi_stop_item()]}, "GF013", "departure")[0]
    assert (s.origin_iata, s.dest_iata) == ("SVO", "BAH")
    assert s.dest_city == "Бахрейн"
    assert s.via == "TBS Тбилиси"


def test_parse_arrival_chain_is_in_flight_order():
    # Табло прилёта: mar1 — откуда летит, SVO — последний (SU1325 MMK→SVO).
    item = {"co": {"code": "SU"}, "flt": "1325", "dat": "2026-09-05T00:00:00+03:00",
            "mar1": {"iata": "MMK", "city": "Мурманск"},
            "mar2": {"iata": "SVO", "city": "Москва"},
            "t_st": "2026-09-05T21:15:00+03:00",          # своя сторона = прилёт в SVO
            "t_st_mar": "2026-09-05T19:00:00+03:00"}      # встречная = вылет из MMK
    s = svo.parse({"items": [item]}, "SU1325", "arrival")[0]
    assert (s.origin_iata, s.dest_iata) == ("MMK", "SVO")
    assert s.via == ""
    assert s.departure.plan == "2026-09-05T19:00:00+03:00"
    assert s.arrival.plan == "2026-09-05T21:15:00+03:00"


def test_parse_multi_stop_arrival_via_in_the_middle():
    item = dict(_multi_stop_item(), mar1={"iata": "BAH", "city": "Бахрейн"},
                mar3={"iata": "SVO", "city": "Москва"})
    s = svo.parse({"items": [item]}, "GF013", "arrival")[0]
    assert (s.origin_iata, s.dest_iata) == ("BAH", "SVO")
    assert s.via == "TBS Тбилиси"


def test_parse_filters_by_exact_number():
    # 'search' на табло нестрогий — чужой номер не должен просочиться.
    assert svo.parse(_payload(), "SU9999", "departure") == []


def test_parse_normalises_spacing_and_case():
    assert svo.parse(_payload(), "su 2128", "departure")


def _su010_item():
    return {"co": {"code": "SU", "name": "Аэрофлот"}, "flt": "010",
            "dat": "2026-12-28T00:00:00+03:00", "t_st": "2026-12-28T09:20:00+03:00",
            "mar1": {"iata": "SVO", "city": "Москва"},
            "mar2": {"iata": "LED", "city": "Санкт-Петербург"}}


@pytest.mark.parametrize("asked", ["SU10", "su 10", "SU010"])
def test_parse_matches_number_padded_with_zeros(asked):
    # Табло пишет «SU 010», человек — «SU10»; номер в снимке — как спросили.
    other = dict(_su010_item(), flt="1010")
    snaps = svo.parse({"items": [other, _su010_item()]}, asked, "departure")
    assert [(s.flight, s.departure.plan) for s in snaps] == [
        (asked.replace(" ", "").upper(), "2026-12-28T09:20:00+03:00")]


def test_parse_ignores_what_is_not_a_flight_number():
    assert svo.parse({"items": [{"co": None, "flt": None}, _su010_item()]}, "SU", "departure") == []


@pytest.mark.parametrize("asked, sent", [
    ("SU10", "SU010"), ("su 6", "SU006"), ("GF013", "GF013"), ("SU100", "SU100"), ("SU2128", "SU2128")])
def test_board_search_gets_padded_number(asked, sent):
    # Поиск табло — подстрокой: на «SU10» оно отдаёт SU1010, SU1056…, но не SU010.
    assert svo._board_no(asked) == sent


def test_fetch_short_number_and_date(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.params["search"])
        later = dict(_su010_item(), dat="2026-12-29T00:00:00+03:00")
        return httpx.Response(200, json={"items": [_su010_item(), later]})

    init = httpx.AsyncClient.__init__
    monkeypatch.setattr(httpx.AsyncClient, "__init__",
                        lambda self, **kw: init(self, transport=httpx.MockTransport(handler), **kw))
    snaps = asyncio.run(svo.SvoSource().fetch("SU10", "2026-12-28", "departure"))
    assert seen == ["SU010"]
    assert [(s.flight, s.date) for s in snaps] == [("SU10", "2026-12-28")]


def test_fetch_uses_new_domain_and_follows_redirects():
    """С 2026-10 табло переехало: www.svo.aero/bitrix/timetable → 301 → svo.su/timetable."""
    payload = _payload()
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.host != "svo.su" or request.url.path != "/timetable/":
            new = request.url.copy_with(host="svo.su", path="/timetable/")
            return httpx.Response(301, headers={"Location": str(new)})
        return httpx.Response(200, json=payload)

    real = httpx.AsyncClient
    real_init = real.__init__

    def init(self, *a, **kw):
        real_init(self, *a, transport=httpx.MockTransport(handler), **kw)
    mp = pytest.MonkeyPatch()
    mp.setattr(real, "__init__", init)
    try:
        snaps = asyncio.run(svo.SvoSource().fetch("SU2128"))
    finally:
        mp.undo()
    assert seen[0].startswith("https://svo.su/timetable/?")      # сразу новый адрес
    assert snaps and snaps[0].flight.replace(" ", "") == "SU2128"

    # старый адрес в константе — всё равно дойдём по редиректам
    mp = pytest.MonkeyPatch()
    mp.setattr(real, "__init__", init)
    mp.setattr(svo, "BASE_URL", "https://www.svo.aero/bitrix/timetable/")
    try:
        seen.clear()
        assert asyncio.run(svo.SvoSource().fetch("SU2128"))
    finally:
        mp.undo()
    assert seen[-1].startswith("https://svo.su/timetable/?") and len(seen) == 2
