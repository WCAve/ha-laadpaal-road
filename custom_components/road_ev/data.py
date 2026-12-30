"""Hulpfuncties om de ruwe locatie-data van de API uit te lezen."""

from __future__ import annotations

import re
from typing import Any


def evses(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Lijst met sockets (EVSE's), of een lege lijst."""
    if not data:
        return []
    result = data.get("evses")
    return result if isinstance(result, list) else []


def free_count(data: dict[str, Any] | None) -> int:
    """Aantal sockets met status AVAILABLE."""
    return sum(1 for evse in evses(data) if evse.get("status") == "AVAILABLE")


def coordinates(data: dict[str, Any] | None) -> tuple[float, float] | None:
    """(lat, lon) van de locatie; de API levert [lon, lat]."""
    geo = (data or {}).get("geoLocation") or {}
    coords = geo.get("coordinates") or []
    if len(coords) != 2:
        return None
    try:
        return float(coords[1]), float(coords[0])
    except (TypeError, ValueError):
        return None


def format_distance(meters: float) -> str:
    """'230 m' of '1,2 km'."""
    if meters >= 1000:
        return f"{meters / 1000:.1f} km".replace(".", ",")
    return f"{round(meters)} m"


def evse_id(evse: dict[str, Any]) -> str:
    """Vast ID van een socket, bv. "NL*NUO*EALF*0075798*1"."""
    return str(evse.get("evseId") or evse.get("evse_id") or evse.get("uid") or "")


def with_sorted_evses(location: dict[str, Any]) -> dict[str, Any]:
    """De locatie met sockets op vaste volgorde.

    De API geeft ze in wisselende volgorde terug, terwijl onze entiteiten
    ("Socket 1") op positie werken. Zonder ID's blijft de volgorde zoals hij is.
    """

    def key(evse: dict[str, Any]) -> tuple[bool, list[tuple[int, int, str]]]:
        code = evse_id(evse)
        parts = [part for part in re.split(r"([0-9]+)", code) if part]
        return not code, [
            (0, int(part), "") if re.fullmatch("[0-9]+", part) else (1, 0, part)
            for part in parts
        ]

    return {**location, "evses": sorted(location["evses"], key=key)}
