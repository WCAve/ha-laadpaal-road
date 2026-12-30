"""Eigen laadsessies uit de "meestal vrij"-statistiek halen.

Een sessie-entiteit uit een andere integratie (bv. de Tap Electric
"Charging status" sensor) vertelt via het attribuut ``outlet_name`` op welke
socket je laadt, bijvoorbeeld ``ALF-0075798-1``. Dat is dezelfde code als
het socket-ID uit de API (``NL*NUO*EALF*0075798*1``), anders geschreven.

Begin en eind komen niet van die sessie-entiteit (die werkt soms pas uren
later bij), maar van de status van onze eigen socket-sensor, die elke minuut
ververst: een periode waarin jouw socket bezet was en die overlapt met een
sessie van jou op die socket, telt helemaal als "van jou".

Per uur: vrij zonder mij = gemiddeld vrij + (deel van het uur dat jij er
stond), afgetopt op het aantal sockets. Dat komt in een eigen statistiek
(``road_ev:vrij_zonder_mij_<id>``); de statistiek van Home Assistant zelf
blijft onaangeroerd.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

# De enige status waarbij je er echt terecht kunt (AVAILABLE in de API).
FREE_STATE = "Vrij"
# Statussen van onze socket-sensor die "bezet" betekenen.
BUSY_STATES = {"Bezet", "Geblokkeerd"}
# Sessie-entiteit: deze waarden betekenen "geen sessie".
INACTIVE_SESSION_STATES = {
    "",
    "idle",
    "not charging",
    "unavailable",
    "unknown",
    "none",
    "off",
}
UNKNOWN_STATES = {"unavailable", "unknown", ""}
_MIN_CODE_LENGTH = 6
# Onderbrekingen tot zo lang knippen een sessie of bezet-periode niet door.
MAX_GAP = timedelta(hours=1)
_CLEARLY_BETTER = timedelta(minutes=5)


class StateLike(Protocol):
    """Wat we van een recorder-State gebruiken."""

    state: str
    attributes: dict[str, Any]
    last_updated: datetime
    last_changed: datetime


@dataclass(frozen=True)
class Interval:
    """Tijdvak [start, end)."""

    start: datetime
    end: datetime

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end

    def overlap_seconds(self, start: datetime, end: datetime) -> float:
        latest = max(self.start, start)
        earliest = min(self.end, end)
        return max((earliest - latest).total_seconds(), 0.0)


def normalize_code(value: Any) -> str:
    """'NL*NUO*EALF*0075798*1' -> 'NLNUOEALF00757981'."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def socket_codes(evse: dict[str, Any]) -> set[str]:
    """Alle codes waaronder een socket bekend kan zijn."""
    return {
        code
        for code in (
            normalize_code(evse.get(key))
            for key in ("evseId", "evse_id", "uid", "physicalReference")
        )
        if code
    }


def match_socket(outlet: Any, evses: Sequence[dict[str, Any]]) -> int | None:
    """Index van de socket die bij een outlet-code hoort, of None.

    Matcht als de genormaliseerde outlet-code gelijk is aan, of het einde is
    van, een code van de socket ("ALF00757981" in "NLNUOEALF00757981").
    """
    code = normalize_code(outlet)
    if len(code) < _MIN_CODE_LENGTH:
        return None
    for index, evse in enumerate(evses):
        if any(c == code or c.endswith(code) for c in socket_codes(evse)):
            return index
    return None


def _is_unknown(state: Any) -> bool:
    return str(state).strip().lower() in UNKNOWN_STATES


def session_intervals(
    rows: Iterable[StateLike], end: datetime
) -> list[tuple[Interval, str]]:
    """(tijdvak, outlet) per sessie die de sessie-entiteit meldde.

    Een korte onderbreking (Home Assistant herstart, API even plat) knipt een
    sessie niet in tweeën.
    """
    result: list[tuple[Interval, str]] = []
    current: tuple[datetime, str, Any] | None = None  # start, outlet, sessie-id
    lost_at: datetime | None = None  # sinds wanneer de status onbekend is

    def close(at: datetime) -> None:
        nonlocal current, lost_at
        stop = lost_at or at
        if current and stop > current[0]:
            result.append((Interval(current[0], stop), current[1]))
        current = lost_at = None

    for row in sorted(rows, key=lambda r: r.last_updated):
        if _is_unknown(row.state):
            lost_at = lost_at or row.last_updated
            continue
        attributes = row.attributes or {}
        outlet = attributes.get("outlet_name")
        active = (
            bool(outlet)
            and str(row.state).strip().lower() not in INACTIVE_SESSION_STATES
        )
        same = (
            active
            and current is not None
            and current[1:] == (str(outlet), attributes.get("session_id"))
            and (lost_at is None or row.last_updated - lost_at <= MAX_GAP)
        )
        if same:
            lost_at = None
            continue
        close(row.last_updated)
        if active:
            current = (row.last_updated, str(outlet), attributes.get("session_id"))
    close(end)
    return result


def busy_intervals(rows: Iterable[StateLike], end: datetime) -> list[Interval]:
    """Aaneengesloten tijdvakken waarin een socket bezet was.

    Was hij voor én na een korte onderbreking bezet, dan telt dat als één tijdvak.
    """
    result: list[Interval] = []
    start: datetime | None = None
    lost_at: datetime | None = None
    for row in sorted(rows, key=lambda r: r.last_changed):
        if _is_unknown(row.state):
            lost_at = lost_at or row.last_changed
            continue
        busy = row.state in BUSY_STATES
        gap_ok = lost_at is None or row.last_changed - lost_at <= MAX_GAP
        if start is not None and not (busy and gap_ok):
            result.append(Interval(start, lost_at or row.last_changed))
            start = None
        if busy and start is None:
            start = row.last_changed
        lost_at = None
    if start is not None and (stop := lost_at or end) > start:
        result.append(Interval(start, stop))
    return result


def _clip(
    intervals: Iterable[Interval], start: datetime | None, end: datetime | None
) -> list[Interval]:
    """Alleen het deel van de tijdvakken tussen start en end."""
    clipped = [
        Interval(max(i.start, start or i.start), min(i.end, end or i.end))
        for i in intervals
    ]
    return [i for i in clipped if i.end > i.start]


def _best_socket(
    session: Interval, busy: dict[int, list[Interval]], expected: int
) -> int:
    """De socket waarvan een bezet-periode het best op de sessie past.

    Alleen voor geschiedenis van vóór v2.13.2, toen de sockets nog van plek
    wisselden. De socket die volgens het ID klopt wint, tenzij een andere
    duidelijk beter past.
    """

    def mismatch(index: int) -> timedelta:
        return min(
            (
                abs(b.start - session.start) + abs(b.end - session.end)
                for b in busy[index]
                if b.overlaps(session)
            ),
            default=timedelta.max,
        )

    best = min(busy, key=mismatch, default=expected)
    if expected in busy and mismatch(expected) - mismatch(best) <= _CLEARLY_BETTER:
        return expected
    return best


def my_intervals(
    session_rows: Iterable[StateLike],
    socket_rows: dict[int, Iterable[StateLike]],
    evses: Sequence[dict[str, Any]],
    end: datetime,
    fixed_since: datetime | None = None,
) -> list[Interval]:
    """Bezet-periodes van jouw socket die overlappen met jouw sessies.

    Vanaf `fixed_since` staan de sockets op vaste volgorde en is het ID
    leidend. Daarvóór kon "Socket 1" een andere socket zijn, en kijken we welke
    qua tijden bij je sessie past. None = altijd op vaste volgorde.
    """
    sessions: list[tuple[Interval, int]] = []
    for interval, outlet in session_intervals(session_rows, end):
        index = match_socket(outlet, evses)
        if index is not None:
            sessions.append((interval, index))
    busy = {index: busy_intervals(rows, end) for index, rows in socket_rows.items()}

    mine: dict[tuple[int, Interval], None] = {}  # geordend en zonder dubbelen
    eras: list[tuple[datetime | None, datetime | None, bool]] = [
        (fixed_since, None, False)
    ]
    if fixed_since is not None:
        eras.insert(0, (None, fixed_since, True))
    for start, stop, guess in eras:
        era_busy = {index: _clip(found, start, stop) for index, found in busy.items()}
        for interval, index in sessions:
            for session in _clip([interval], start, stop):
                socket = _best_socket(session, era_busy, index) if guess else index
                for found in era_busy.get(socket, []):
                    if found.overlaps(session):
                        mine[(socket, found)] = None
    return sorted((i for _, i in mine), key=lambda i: i.start)


def known_since(rows: Iterable[StateLike]) -> datetime | None:
    """Vanaf wanneer een entiteit een echte waarde heeft in de geschiedenis."""
    return min((r.last_updated for r in rows if not _is_unknown(r.state)), default=None)


def hourly_fractions(
    intervals: Sequence[Interval], hours: Iterable[datetime]
) -> dict[datetime, float]:
    """Per uur (start) het deel van het uur dat jij een socket bezette.

    Twee sockets tegelijk (komt in de praktijk niet voor) telt dubbel.
    """
    result: dict[datetime, float] = {}
    for hour in hours:
        end = hour + timedelta(hours=1)
        seconds = sum(i.overlap_seconds(hour, end) for i in intervals)
        if seconds:
            result[hour] = seconds / 3600
    return result


def corrected_mean(base_mean: float, mine: float, total: int | None) -> float:
    """Gemiddeld vrij zonder jou, nooit meer dan het aantal sockets."""
    value = base_mean + mine
    if total:
        value = min(value, float(total))
    return round(value, 4)


_MIN_KNOWN_MINUTES = 30


def free_chance(
    socket_rows: dict[int, Sequence[StateLike]],
    mine: Sequence[Interval],
    hours: Iterable[datetime],
) -> dict[datetime, float]:
    """Per uur het deel van de tijd dat er minstens één socket vrij was.

    Bemonsterd per minuut. Een socket die jij bezette telt als vrij (zonder
    jou was hij dat geweest). Alleen "Vrij" telt als vrij: een socket die
    buiten gebruik, gereserveerd of onbekend is, is geen plek. Minuten waarin
    een sensor geen waarde had (bv. API plat) tellen niet mee; met minder dan
    30 bekende minuten krijgt het uur geen waarde.
    """
    timelines: list[tuple[list[datetime], list[str]]] = []
    for rows in socket_rows.values():
        ordered = sorted(rows, key=lambda r: r.last_changed)
        timelines.append(
            ([r.last_changed for r in ordered], [r.state for r in ordered])
        )
    if not timelines:
        return {}

    result: dict[datetime, float] = {}
    for hour in hours:
        known = free = 0
        for minute in range(60):
            moment = hour + timedelta(minutes=minute, seconds=30)
            mine_now = any(i.start <= moment < i.end for i in mine)
            states: list[str] = []
            for times, values in timelines:
                pos = bisect.bisect_right(times, moment) - 1
                states.append(values[pos] if pos >= 0 else "")
            if any(state in UNKNOWN_STATES for state in states):
                continue
            known += 1
            if mine_now or FREE_STATE in states:
                free += 1
        if known >= _MIN_KNOWN_MINUTES:
            result[hour] = round(free / known, 4)
    return result
