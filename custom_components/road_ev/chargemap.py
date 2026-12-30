"""Tweede bron: de (onofficiële) kaart-API van Chargemap.

Voor palen die niet op de kaart van Road staan. Het antwoord wordt omgezet naar
het formaat van Road, zodat de rest van de integratie geen verschil merkt.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import aiohttp

from .api import (
    RoadConnectionError,
    RoadFormatError,
    RoadLocationNotFoundError,
    parse_location,
)
from .const import (
    API_TIMEOUT,
    CHARGEMAP_BASE_URL,
    CHARGEMAP_PREFIX,
    CHARGEMAP_USER_AGENT,
)

_HEADERS = {"Accept": "application/json", "User-Agent": CHARGEMAP_USER_AGENT}

_STATUS = {
    "AVAILABLE": "AVAILABLE",
    "UNAVAILABLE": "OCCUPIED",
    "OUT_OF_ORDER": "OUTOFORDER",
}
# Palen die een lege socket als defect melden en een bezette als beschikbaar.
_STATUS_SWAPPED = {
    "AVAILABLE": "OCCUPIED",
    "UNAVAILABLE": "OCCUPIED",
    "OUT_OF_ORDER": "AVAILABLE",
}


def is_chargemap(location_id: str) -> bool:
    """Komt deze laadpaal van Chargemap?"""
    return location_id.startswith(CHARGEMAP_PREFIX)


def location_id_from_input(text: str) -> str | None:
    """Location ID uit een Chargemap-nummer of een link met pool_id."""
    match = re.fullmatch(r"\s*(\d+)\s*", text) or re.search(r"pool_id=(\d+)", text)
    return f"{CHARGEMAP_PREFIX}{match[1]}" if match else None


def to_road(
    location_id: str, pool: dict[str, Any], stations: Any, swapped: bool
) -> dict[str, Any]:
    """Zet het antwoord van Chargemap om naar een locatie van Road."""
    statuses = _STATUS_SWAPPED if swapped else _STATUS
    try:
        sockets = [
            {
                "evseId": connector.get("remote_identifier") or str(connector["id"]),
                "status": statuses.get(connector["realtime_status"], "UNKNOWN"),
                "maxPower": connector.get("power"),
                "connectors": [],
            }
            for station in stations["stations"]
            for evse in station["evses"]
            for connector in evse["connectors"]
        ]
        coordinates = pool.get("coordinates") or {}
        location = {
            "id": location_id,
            "address": pool.get("street_name"),
            "city": pool.get("city"),
            "operator": {"name": (pool.get("network") or {}).get("name")},
            "geoLocation": {"coordinates": [coordinates["lon"], coordinates["lat"]]}
            if {"lon", "lat"} <= coordinates.keys()
            else {},
            "evses": sockets,
        }
    except (AttributeError, KeyError, TypeError) as err:
        raise RoadFormatError(f"Onverwacht antwoord van Chargemap: {err!r}") from err
    if not sockets:
        raise RoadLocationNotFoundError(f"Geen sockets gevonden voor {location_id}")
    return parse_location(location_id, {location_id: location})


class ChargemapSource:
    """Haalt één laadpaal op bij Chargemap."""

    def __init__(self, session: aiohttp.ClientSession, swapped: bool = False) -> None:
        """Initialiseer de bron."""
        self._session = session
        self._swapped = swapped
        self._pool: dict[str, Any] | None = None

    async def async_get(self, location_id: str) -> dict[str, Any]:
        """Actuele data van de laadpaal, in het formaat van Road."""
        number = location_id.removeprefix(CHARGEMAP_PREFIX)
        if self._pool is None:  # adres en aanbieder veranderen niet
            self._pool = await self._get(f"community-pools/pools/{number}")
        stations = await self._get(f"community/pool/{number}/stations.json")
        return to_road(location_id, self._pool, stations, self._swapped)

    async def _get(self, path: str) -> dict[str, Any]:
        try:
            async with asyncio.timeout(API_TIMEOUT):
                async with self._session.get(
                    f"{CHARGEMAP_BASE_URL}{path}", headers=_HEADERS
                ) as response:
                    if response.status == 404:
                        raise RoadLocationNotFoundError(f"Chargemap kent {path} niet")
                    response.raise_for_status()
                    result = await response.json(content_type=None)
        except TimeoutError as err:
            raise RoadConnectionError("Timeout bij verbinding met Chargemap") from err
        except (aiohttp.ClientError, ValueError) as err:
            raise RoadConnectionError(f"Fout van Chargemap: {err}") from err
        if not isinstance(result, dict):
            raise RoadFormatError("Onverwacht antwoord van Chargemap")
        return result
