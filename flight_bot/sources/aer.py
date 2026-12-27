"""Источник: табло Сочи (AER). JSON, которым пользуется сама страница табло, ключ не нужен.

    GET https://aer.aero/flights/online-schedule/?day_departure=<день>&day_arrival=<день>
        день — yesterday|today|tomorrow, заголовок Bx-ajax: true (без него — HTML страницы)
    → {"DEPARTURE": [ {flightNumber "SU-1133", codeschare, direction "МОСКВА / ШРМ",
        timeArrivalFull "2026.12.27 01:30" (план СВОЕЙ стороны, и на вылете тоже),
        time "01:31" + newDate "27.12" (оценка/факт), status, terminal, gate,
        placeCheckIn (стойки), timeCheckIn "22:30-00:50", timeBoarding,
        timeDeparture, timeArrival (время другого аэропорта), flightType, …} ], "ARRIVAL": […]}

Один ответ на день — весь аэропорт в обе стороны: держим DAY_TTL_SEC. Ленты багажа нет.
С зарубежного адреса сайт не отвечает — Fetcher идёт через RU-прокси; платный scrape.do
этому источнику не даём (paid_reserve). На неизвестный день сайт молча отдаёт сегодня.
День табло включает и перенесённые со вчера рейсы: дату берём из плана, не из запроса.

Время другого аэропорта сайт пишет по Москве. Сверено 27.12.2026 с SVO, LED, DXB и AirLabs:
сходится везде, кроме Абу-Даби (на 40 минут). Поэтому ставим его только городам из
MSK_OFFSET, остальным оставляем пустым.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from flight_bot import airports
from flight_bot.http import Fetcher, SharedFetch
from flight_bot.models import Boarding, Checkin, FlightSnapshot, Leg
from flight_bot.sources.base import FlightSource
from flight_bot.sources.led import canon

BASE_URL = "https://aer.aero/flights/online-schedule/"
MSK = timezone(timedelta(hours=3))
DAY_TTL_SEC = 60.0
DAYS = {-1: "yesterday", 0: "today", 1: "tomorrow"}

# Как табло пишет города, которых так нет в справочнике.
PLACES = {
    "МОСКВА / ШРМ": "SVO", "МОСКВА / ДМД": "DME", "МОСКВА / ВНК": "VKO",
    "С.-ПЕТЕРБУРГ": "LED", "МИН.ВОДЫ": "MRV", "СТАМБУЛ (НЬЮ)": "IST", "ДУБАЙ / АЛЬ-МАКТУМ": "DWC",
}
# Пояс другого аэропорта (часы от UTC). Только места без перехода на летнее время.
MSK_OFFSET = {
    **dict.fromkeys(("SVO", "DME", "VKO", "LED", "KZN", "GOJ", "MCX", "MRV", "IAR", "KVX", "IST"), 3),
    **dict.fromkeys(("KUF", "GSV", "ULV", "ASF", "TBS", "BUS", "EVN", "LWN", "DXB", "DWC"), 4),
    **dict.fromkeys(("SVX", "CEK", "PEE", "UFA", "TJM", "SGC", "MQF", "NUX", "SLY", "TAS", "SKD"), 5),
    **dict.fromkeys(("OVB", "KJA"), 7),
}
DEPARTED = ("вылетел",)
ARRIVED = ("прибыл", "совершил посадку", "выдача багажа", "приземлился")
_CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _plan(raw: Optional[str]) -> Optional[datetime]:
    """«2026.12.27 01:30» → время с поясом Сочи."""
    try:
        return datetime.strptime(str(raw or ""), "%Y.%m.%d %H:%M").replace(tzinfo=MSK)
    except ValueError:
        return None


def _actual(plan: datetime, item: dict) -> datetime:
    """Оценка или факт своей стороны: time, а дата — из newDate, если рейс ушёл на другой день."""
    m = _CLOCK_RE.match(str(item.get("time") or "").strip())
    if not m:
        return plan
    at = plan.replace(hour=int(m[1]), minute=int(m[2]))
    new = re.match(r"^(\d\d)\.(\d\d)$", str(item.get("newDate") or ""))
    if not new:      # дату табло пишет только при переносе; мелкий сдвиг через полночь распознаём сами
        if at < plan - timedelta(hours=20):                                 # 23:55 → 00:05
            return at + timedelta(days=1)
        if at > plan + timedelta(hours=20) and not item.get("oldTime"):     # 00:10 → 23:55, раньше плана
            return at - timedelta(days=1)
        return at
    try:
        at = at.replace(month=int(new[2]), day=int(new[1]))
    except ValueError:
        return plan
    if at < plan - timedelta(days=180):      # план 31.12, вылет 01.01
        at = at.replace(year=at.year + 1)
    elif at > plan + timedelta(days=180):
        at = at.replace(year=at.year - 1)
    return at


def _iso(at: Optional[datetime]) -> Optional[str]:
    return at.isoformat() if at else None


def _window(raw: object, anchor: datetime) -> tuple:
    """«22:30-00:50» → начало и конец, считая назад от вылета. Вылетел раньше срока —
    конец окна может оказаться чуть позже вылета."""
    start, _, end = str(raw or "").partition("-")

    def before(clock: str, limit: datetime, slack: int = 0) -> Optional[datetime]:
        m = _CLOCK_RE.match(clock.strip())
        if not m:
            return None
        at = limit.replace(hour=int(m[1]), minute=int(m[2]))
        return at if at <= limit + timedelta(hours=slack) else at - timedelta(days=1)
    finish = before(end, anchor, slack=3)
    return before(start, finish or anchor), finish


def _place(direction: str) -> tuple:
    """(IATA, город) по надписи табло; незнакомый город — без кода."""
    raw = " ".join(str(direction or "").split()).upper()
    iata = PLACES.get(raw) or airports.iata(raw) or ""
    return iata, airports.city(iata) or raw.title()


def _other_side(iata: str, clock: object, own: datetime, before: bool) -> Leg:
    """План другого аэропорта: по Москве → местное время; неизвестный пояс — пусто."""
    m = _CLOCK_RE.match(clock.strip()) if isinstance(clock, str) else None
    if not m or iata not in MSK_OFFSET:
        return Leg()
    at = own.replace(hour=int(m[1]), minute=int(m[2]))
    if before and at >= own:
        at -= timedelta(days=1)
    elif not before and at <= own:
        at += timedelta(days=1)
    return Leg(plan=at.astimezone(timezone(timedelta(hours=MSK_OFFSET[iata]))).isoformat())


def _numbers(item: dict) -> set:
    """Номер рейса и кодшеры: на вылете они списком, на прилёте строкой."""
    share = item.get("codeschare")
    share = share if isinstance(share, list) else [share]
    return {canon(str(n)) for n in [item.get("flightNumber"), *share] if n}


def build(item: dict, wanted: str, direction: str) -> Optional[FlightSnapshot]:
    plan = _plan(item.get("timeArrivalFull"))
    if plan is None:
        return None
    status = " ".join(str(item.get("status") or "").split())
    low = status.lower()
    at = _actual(plan, item)
    departing = direction == "departure"
    done = low.startswith(DEPARTED + ARRIVED if departing else ARRIVED)
    own = Leg(plan=_iso(plan), est=_iso(at) if at != plan and not done else None, fact=_iso(at) if done else None)
    iata, city = _place(item.get("direction") or "")
    checkin, boarding = Checkin(), Boarding()
    if departing:
        start, finish = _window(item.get("timeCheckIn"), at)
        gate_open, gate_shut = _window(item.get("timeBoarding"), at)
        # Факта фаз табло не помечает: о нём говорит только статус.
        leaving = done or low.startswith("отправляется")
        on_board = leaving or "посадка" in low
        checkin = Checkin(desks=str(item.get("placeCheckIn") or ""),
                          start_plan=_iso(start), finish_plan=_iso(finish),
                          start_fact=_iso(start) if on_board or low.startswith("регистрация") else None,
                          finish_fact=_iso(finish) if leaving else None)
        boarding = Boarding(start_fact=_iso(gate_open) if on_board else None,
                            finish_fact=_iso(gate_shut) if leaving else None,
                            start_min=str(int((at - gate_open).total_seconds() // 60))
                            if gate_open and gate_open < at else "")
        legs = own, _other_side(iata, item.get("timeArrival"), plan, before=False)
    else:
        legs = _other_side(iata, item.get("timeDepartureold") or item.get("timeDeparture"), plan, before=True), own
    here, there = ("AER", "Сочи"), (iata, city)
    origin, dest = (here, there) if departing else (there, here)
    return FlightSnapshot(
        flight=wanted, date=plan.date().isoformat(), direction=direction,
        origin_iata=origin[0], dest_iata=dest[0], origin_city=origin[1], dest_city=dest[1],
        status=status, departure=legs[0], arrival=legs[1], checkin=checkin, boarding=boarding,
        airline=item.get("airline") or "", aircraft=item.get("flightType") or "",
        terminal=str(item.get("terminal") or ""), gate=str(item.get("gate") or ""),
        source=AerSource.name, key=str(item.get("flightNumberHref") or ""),
    )


def parse(payload: dict, flight_no: str, direction: str) -> List[FlightSnapshot]:
    """Чистый парсер ответа — без сети."""
    wanted = canon(flight_no)
    if not wanted:
        return []
    items = payload.get("DEPARTURE" if direction == "departure" else "ARRIVAL") or []
    snaps = (build(it, wanted, direction) for it in items if isinstance(it, dict) and wanted in _numbers(it))
    return [s for s in snaps if s]


class AerSource(FlightSource):
    name = "aer.aero"
    paid_reserve = False      # только бесплатные ступени: scrape.do этому табло не подключаем

    def __init__(self, timeout: float = 20.0):
        self.fetcher = Fetcher(timeout=timeout)
        self._days = SharedFetch(DAY_TTL_SEC)

    async def _board(self, day: str) -> dict:
        payload = json.loads(await self.fetcher.get(
            BASE_URL, {"day_departure": day, "day_arrival": day}, headers={"Bx-ajax": "true"}))
        if not isinstance(payload, dict) or not all(
                isinstance(payload.get(side), list) for side in ("DEPARTURE", "ARRIVAL")):
            raise ValueError("табло Сочи: незнакомый ответ")
        return payload

    async def fetch(self, flight_no: str, date: Optional[str] = None,
                    direction: str = "departure") -> List[FlightSnapshot]:
        today = datetime.now(MSK).date()
        if date:
            shifts = [(datetime.fromisoformat(date).date() - today).days]
        else:
            shifts = [0, 1]      # вчерашние рейсы поиск всё равно отбрасывает
        found = {}
        for shift in shifts:
            if shift not in DAYS:
                continue
            # Ключ с датой: после полуночи «today» — уже другой день.
            board = await self._days.get((today, shift), lambda d=DAYS[shift]: self._board(d))
            for s in parse(board, flight_no, direction):
                if not date or s.date == date:
                    found.setdefault(s.key, s)      # перенесённый рейс стоит на табло двух дней
        return list(found.values())
