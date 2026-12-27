"""Источник: онлайн-табло Шереметьево (SVO).

Публичный JSON под табло (с 2026-10 — домен svo.su; старый
www.svo.aero/bitrix/timetable/ отвечает 301 → svo.su/timetable/):
    GET https://svo.su/timetable/?search=<номер>&direction=<dir>&perPage=50
    → {"items": [ {co:{code}, flt, dat, mar1, mar2, t_st/t_et/..., term, gate_id} ]}

Ключ не нужен, антибота нет. Поиск на стороне табло нестрогий — фильтруем сами.
Номер короче трёх цифр табло дополняет нулями («SU 010») и ищет подстрокой: «SU10»
даёт SU1010, SU1056…, но не SU010. Поэтому спрашиваем с нулями, сверяем без них.
Маппинг план/оценка/факт по сторонам выверен на боевом flight_watch.py сайта.
"""
from __future__ import annotations

import urllib.parse
from typing import List, Optional

from flight_bot.models import Boarding, Checkin, FlightSnapshot, Leg
from flight_bot.sources.base import FlightSource
from flight_bot.sources.led import canon

BASE_URL = "https://svo.su/timetable/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _port(node: Optional[dict]) -> dict:
    node = node or {}
    return {
        "iata": (node.get("iata") or "").strip(),
        "city": (node.get("city") or "").strip(),
    }


def _board_no(flight_no: str) -> str:
    """«SU10» → «SU010», как пишет табло; не похоже на номер — без изменений."""
    no = canon(flight_no)
    return f"{no[:2]}{no[2:].zfill(3)}" if no else flight_no


def _shape(item: dict, direction: str, flight: str) -> FlightSnapshot:
    """Один item табло → нормализованный снапшот. flight — номер, как его спросили.

    mar1…mar5 — маршрут В ПОРЯДКЕ ПОЛЁТА для обоих направлений: на табло
    вылета mar1 = SVO, на табло прилёта mar1 = аэропорт отправления, а SVO —
    последний (SU1325: mar1 = MMK, mar2 = SVO). У рейса с промежуточной
    посадкой (GF013 SVO→TBS→BAH) середина цепочки — «через». Направление
    влияет только на времена: своя сторона t_st/t_et/t_at — это SVO, встречная
    t_st_mar/marArrivalEt/t_at_mar — другой конец маршрута.
    """
    co = item.get("co") or {}
    chain = [_port(item.get(f"mar{i}")) for i in range(1, 6)]
    chain = [p for p in chain if p["iata"]]
    origin = chain[0] if chain else _port(None)
    dest = chain[-1] if chain else _port(None)
    via = ", ".join(" ".join(filter(None, (p["iata"], p["city"]))) for p in chain[1:-1])
    gate = (item.get("gate_id") or "").strip()
    old_gate = (item.get("old_gate_id") or "").strip()

    own = Leg(plan=item.get("t_st"), est=item.get("t_et"),
              fact=item.get("t_otpr") if direction == "departure" else item.get("t_at"))
    mar = Leg(plan=item.get("t_st_mar"), est=item.get("marArrivalEt"),
              fact=item.get("t_at_mar"))

    if direction == "arrival":
        departure, arrival = mar, own
    else:
        departure, arrival = own, mar

    return FlightSnapshot(
        flight=flight,
        date=(item.get("dat") or "")[:10],
        direction=direction,
        origin_iata=origin["iata"],
        dest_iata=dest["iata"],
        origin_city=origin["city"],
        dest_city=dest["city"],
        via=via,
        status=(item.get("vip_status_rus") or item.get("vip_status") or "").strip(),
        departure=departure,
        arrival=arrival,
        checkin=Checkin(
            desks=(item.get("chin_id") or "").strip(),
            start_plan=item.get("estimated_chin_start"),
            finish_plan=item.get("estimated_chin_finish"),
            start_fact=item.get("t_chin_start"),
            finish_fact=item.get("t_chin_finish"),
        ),
        boarding=Boarding(
            start_fact=item.get("t_boarding_start"),
            finish_fact=item.get("t_bording_finish"),   # sic: опечатка в API табло
            start_min=str(item.get("planed_board_start") or ""),
        ),
        airline=(co.get("name") or "").strip(),
        aircraft=(item.get("aircraft_type_name") or "").strip(),
        terminal=(item.get("term") or "").strip(),
        gate=gate,
        gate_prev=old_gate if old_gate and old_gate != gate else "",
        gate_terminal=(item.get("term_gate") or "").strip(),
        baggage_belt=(item.get("bbel_id") or "").strip(),
        source="svo.aero",
        key=str(item.get("i_id") or item.get("id") or ""),
    )


def parse(payload: dict, flight_no: str, direction: str = "departure") -> List[FlightSnapshot]:
    """Чистый парсер ответа табло — без сети, отсюда тестируемость."""
    wanted = flight_no.replace(" ", "").upper()
    number = canon(wanted)
    if not number:
        return []
    out: List[FlightSnapshot] = []
    for item in payload.get("items") or []:
        code = (item.get("co") or {}).get("code") or ""
        if canon(f"{code}{item.get('flt') or ''}") == number:
            out.append(_shape(item, direction, wanted))
    return out


class SvoSource(FlightSource):
    name = "svo.aero"

    def __init__(self, timeout: float = 15.0):
        self._timeout = timeout

    async def fetch(
        self,
        flight_no: str,
        date: Optional[str] = None,
        direction: str = "departure",
    ) -> List[FlightSnapshot]:
        import httpx  # ленивый импорт: тесты парсера не тянут сеть

        query = urllib.parse.urlencode(
            {"search": _board_no(flight_no), "direction": direction, "perPage": "50"}
        )
        headers = {"Accept": "application/json", "User-Agent": UA}
        # follow_redirects: следующий переезд табло не должен ронять источник (301 → ошибка).
        async with httpx.AsyncClient(timeout=self._timeout, headers=headers,
                                     follow_redirects=True) as client:
            resp = await client.get(f"{BASE_URL}?{query}")
            resp.raise_for_status()
            payload = resp.json()
        items = parse(payload, flight_no, direction)
        # Табло держит несколько суток; если дату задали — оставляем только её.
        return [s for s in items if not date or s.date == date]
