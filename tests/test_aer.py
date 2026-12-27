"""Табло Сочи (AER) на реальных строках ответа 27.12.2026 (подмножество рейсов)."""
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from flight_bot import config, registry
from flight_bot.diff import diff_snapshots
from flight_bot.models import is_cancelled
from flight_bot.render import countdown
from flight_bot.sources import aer

FX = json.loads((Path(__file__).parent / "fixtures" / "aer_board.json").read_text())


def one(no, direction="departure", day="today", **changes):
    board = FX[day]
    if changes:
        board = {k: [dict(x, **changes) for x in v] for k, v in board.items()}
    return aer.parse(board, no, direction)[0]


def test_departed_flight_has_fact_gate_desks_and_both_sides():
    s = one("SU1133")
    assert (s.flight, s.date, s.origin_iata, s.dest_iata, s.dest_city) == (
        "SU1133", "2026-12-27", "AER", "SVO", "Москва")
    assert (s.terminal, s.gate, s.checkin.desks) == ("1", "21, 22", "15")
    assert (s.departure.plan, s.departure.est, s.departure.fact) == (
        "2026-12-27T01:30:00+03:00", None, "2026-12-27T01:31:00+03:00")
    assert s.arrival.plan == "2026-12-27T04:55:00+03:00" and s.arrival.fact is None
    # Регистрация началась накануне вечером.
    assert s.checkin.start_fact == "2026-12-26T22:30:00+03:00"
    assert s.checkin.finish_fact == "2026-12-27T00:50:00+03:00"


def test_flight_moved_to_next_day_keeps_its_planned_date():
    s = one("DP114")
    assert s.date == "2026-12-26" and s.departure.fact == "2026-12-27T00:58:00+03:00"
    assert s.checkin.start_plan == "2026-12-26T21:05:00+03:00"
    assert s.boarding.start_fact == "2026-12-27T00:09:00+03:00"
    a = one("DP338", "arrival")
    assert a.date == "2026-12-26" and a.arrival.fact == "2026-12-27T01:21:00+03:00"
    assert a.departure.plan == "2026-12-26T16:25:00+03:00"


def test_delay_is_estimate_and_new_year_does_not_lose_the_year():
    s = one("DP329")
    assert s.departure.est == "2026-12-27T18:05:00+03:00" and s.departure.fact is None
    assert s.checkin.start_fact is None
    s = one("DP329", timeArrivalFull="2026.12.31 23:50", newDate="01.01", time="02:10")
    assert (s.date, s.departure.est) == ("2026-12-31", "2027-01-01T02:10:00+03:00")
    # Мелкий сдвиг через полночь табло может отдать без даты.
    s = one("DP329", timeArrivalFull="2026.12.27 23:55", newDate=None, time="00:05")
    assert s.departure.est == "2026-12-28T00:05:00+03:00"


def test_phases_come_from_status():
    s = one("DP323")
    assert s.checkin.start_fact == "2026-12-27T13:34:00+03:00" and s.checkin.finish_fact is None
    assert s.boarding.start_fact is None and s.gate == "9"
    s = one("S72042")
    assert s.checkin.finish_fact and s.boarding.finish_fact and s.departure.fact is None


def test_cancelled():
    s = one("A45185", day="tomorrow")
    assert is_cancelled(s) and s.departure.fact is None and s.checkin.start_plan is None
    assert s.arrival.plan == "2026-12-29T04:20:00+05:00"      # 02:20 МСК следующего дня


def test_other_side_is_local_time_and_abu_dhabi_is_not_trusted():
    assert one("S75103", "arrival").departure.plan == "2026-12-27T10:45:00+07:00"
    assert one("A45088", "arrival").departure.plan == "2026-12-27T05:30:00+04:00"
    s = one("EY857", "arrival")
    assert (s.origin_iata, s.arrival.fact) == ("AUH", "2026-12-27T11:43:00+03:00")
    assert s.departure.plan is None
    assert one("EY858").arrival.plan is None


@pytest.mark.parametrize("status", ["Прибыл", "Совершил посадку", "Выдача багажа"])
def test_arrival_statuses_that_mean_landed(status):
    assert one("SU1134", "arrival", status=status).arrival.fact == "2026-12-27T13:49:00+03:00"


def test_delayed_arrival_is_not_called_airborne():
    now = datetime(2026, 12, 27, 11, 20, tzinfo=timezone.utc)
    assert countdown(one("DP330", "arrival"), now).startswith("До прилёта")
    assert countdown(one("A45088", "arrival"), now).startswith("В пути")


@pytest.mark.parametrize("board", ["SU-010", "SU 010", "SU-10"])
@pytest.mark.parametrize("asked", ["SU10", "su 010"])
def test_short_number_matches_with_zeros(board, asked):
    assert one(asked, flightNumber=board).flight == "SU10"


def test_codeshare_is_list_or_string_and_junk_is_skipped():
    assert one("A41050").gate == "1, 2" and one("A41103", "arrival").origin_iata == "OVB"
    assert aer.parse(FX["today"], "XX", "departure") == []
    broken = {"DEPARTURE": [None, dict(FX["today"]["DEPARTURE"][0], timeArrivalFull=None),
                            {"flightNumber": "4312D", "timeArrivalFull": "2026.12.27 10:00"}], "ARRIVAL": None}
    assert aer.parse(broken, "DP114", "departure") == [] and aer.parse(broken, "DP114", "arrival") == []


def test_unknown_city_is_kept_without_code():
    row = dict(FX["today"]["DEPARTURE"][1], direction="ГДЕ-ТО ТАМ")
    s = aer.parse({"DEPARTURE": [row]}, "SU1133", "departure")[0]
    assert (s.dest_iata, s.dest_city, s.arrival.plan) == ("", "Где-То Там", None)


def test_events_between_two_polls():
    planned = one("SU1133", day="tomorrow")
    checkin = one("SU1133", day="tomorrow", status="Регистрация", placeCheckIn="15", gate="21, 22")
    text = "\n".join(diff_snapshots(planned, checkin))
    assert "Началась регистрация" in text and "21, 22" in text
    gone = one("SU1133", day="tomorrow", status="Вылетел", time="01:31", gate="21, 22")
    assert "взлетел в 01:31" in "\n".join(diff_snapshots(checkin, gone))


class _Fetcher:
    def __init__(self):
        self.calls = []

    async def get(self, url, params=None, headers=None):
        self.calls.append((params["day_departure"], params["day_arrival"], headers))
        return json.dumps(FX.get(params["day_departure"], {"DEPARTURE": [], "ARRIVAL": []}))


@pytest.fixture
def source(monkeypatch):
    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 27, 14, 0, tzinfo=aer.MSK)
    monkeypatch.setattr(aer, "datetime", Now)
    src = aer.AerSource()
    src.fetcher = _Fetcher()
    return src


def test_one_request_per_day_serves_both_directions(source):
    async def go():
        assert (await source.fetch("EY858", "2026-12-27", "departure"))[0].gate == "23, 24"
        assert (await source.fetch("EY857", "2026-12-27", "arrival"))[0].dest_iata == "AER"
    asyncio.run(go())
    assert source.fetcher.calls == [("today", "today", {"Bx-ajax": "true"})]


def test_dates_outside_the_board_are_not_requested(source):
    assert asyncio.run(source.fetch("SU1133", "2027-01-05", "departure")) == []
    assert source.fetcher.calls == []


def test_without_date_today_and_tomorrow(source):
    got = asyncio.run(source.fetch("SU1133"))
    assert [s.date for s in got] == ["2026-12-27", "2026-12-28"]
    assert [c[0] for c in source.fetcher.calls] == ["today", "tomorrow"]


def test_html_or_foreign_json_is_an_error_not_an_empty_board(source):
    async def html(*a, **kw):
        return "<!doctype html>"

    async def other(*a, **kw):
        return "{}"
    for answer in (html, other):
        source.fetcher.get = answer
        with pytest.raises(ValueError):
            asyncio.run(source.fetch("SU1133", "2026-12-27"))


def test_never_uses_paid_reserve(monkeypatch):
    src, other = aer.AerSource(), registry.LedSource()
    monkeypatch.setattr(registry, "SOURCES", [src, other])
    monkeypatch.setenv("SCRAPEDO_API_KEY", "x")
    monkeypatch.setenv("RU_PROXY_URL", "socks5://127.0.0.1:1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    registry.configure(config.load())
    assert src.fetcher.api_key == "" and src.fetcher.ru_proxy_url
    assert other.fetcher.api_key == "x"


def test_fetcher_passes_header_on_both_own_hops():
    from flight_bot.http import Fetcher
    seen = []

    def factory(proxy=None, **kw):
        def handler(request):
            seen.append((proxy, request.headers.get("Bx-ajax")))
            if proxy is None:
                raise httpx.ConnectTimeout("x", request=request)
            return httpx.Response(200, text="{}")
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw)
    f = Fetcher(ru_proxy_url="socks5://p", client_factory=factory)
    asyncio.run(f.get("https://aer.aero/", headers={"Bx-ajax": "true"}))
    assert seen == [(None, "true"), ("socks5://p", "true")]


def test_earlier_than_plan_across_midnight():
    early = dict(timeArrivalFull="2026.12.28 00:10", time="23:55", newDate=None, oldTime=False)
    assert one("EY857", "arrival", **early).arrival.fact == "2026-12-27T23:55:00+03:00"
    assert one("SU1133", **early).departure.fact == "2026-12-27T23:55:00+03:00"
    # А задержка почти на сутки в пределах дня остаётся задержкой.
    late = one("DP329", **dict(early, oldTime="00:10"))
    assert late.departure.est == "2026-12-28T23:55:00+03:00"


def test_early_departure_keeps_boarding_on_the_same_day():
    s = one("EY858", time="13:05")
    assert s.boarding.finish_fact == "2026-12-27T13:12:00+03:00"
    assert s.boarding.start_fact == "2026-12-27T12:49:00+03:00"


def test_status_flapping_does_not_repeat_checkin_push():
    from flight_bot.poller import keep_known
    checkin = one("DP323")
    delayed = keep_known(checkin, one("DP323", status="Задержан"))
    assert delayed.checkin.start_fact == checkin.checkin.start_fact
    again = keep_known(delayed, one("DP323"))
    assert not any("Началась" in x for x in diff_snapshots(checkin, delayed) + diff_snapshots(delayed, again))
    boarding = keep_known(again, one("DP323", status="Посадка"))
    assert "Началась посадка" in "\n".join(diff_snapshots(again, boarding))
    hidden = keep_known(boarding, one("DP323", status="Задержан"))
    assert not any("Началась" in x for x in diff_snapshots(hidden, keep_known(hidden, one("DP323", status="Посадка"))))


@pytest.mark.parametrize("junk", [5, True, {"a": 1}, [None, 7]])
def test_one_broken_row_does_not_hide_the_board(junk):
    good = FX["today"]["DEPARTURE"][1]
    bad = dict(good, codeschare=junk, timeArrivalFull=junk, direction=junk, time=junk, timeCheckIn=junk)
    assert len(aer.parse({"DEPARTURE": [bad, good]}, "SU1133", "departure")) == 1


@pytest.mark.parametrize("status", ["Задержан", "Задерживается"])
def test_delayed_words_of_all_boards(status):
    now = datetime(2026, 12, 27, 11, 20, tzinfo=timezone.utc)
    assert countdown(one("DP330", "arrival", status=status), now).startswith("До прилёта")


def test_status_flapping_does_not_repeat_finish_push():
    from flight_bot.poller import keep_known
    leaving = one("DP323", status="Отправляется")
    delayed = keep_known(leaving, one("DP323", status="Задержан"))
    changes = diff_snapshots(delayed, keep_known(delayed, one("DP323", status="Отправляется")))
    assert not any("закончилась" in x for x in changes)


def test_dme_gate_survives_reserve_source():
    import dataclasses

    from flight_bot.poller import keep_known
    reserve = dataclasses.replace(one("DP323"), source="airlabs", gate="12")
    assert keep_known(reserve, dataclasses.replace(reserve, source="dme.ru", gate="")).gate == "12"


def test_stale_boarding_window_has_no_negative_minutes():
    assert one("EY858", time="12:45").boarding.start_min == ""
