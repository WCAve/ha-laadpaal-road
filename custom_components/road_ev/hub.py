"""Eén verzoek per minuut voor alle laadpalen samen.

Elke laadpaal heeft zijn eigen coordinator met een eigen timer. De eerste die
aan de beurt is haalt alle palen in één keer op; de rest krijgt het resultaat
toegestuurd, waardoor ook hun timer opnieuw begint. Vraagt een andere paal
vlak daarna (of tegelijk), dan deelt hij hetzelfde antwoord.
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .api import RoadApiClient, parse_location
from .chargemap import is_chargemap
from .const import CONF_LOCATION_ID, DOMAIN

DATA_HUB = f"{DOMAIN}_hub"
# Zo lang geldt een antwoord (of fout) ook voor de andere palen, in seconden.
REUSE_SECONDS = 10


@callback
def async_get_hub(hass: HomeAssistant, api: RoadApiClient) -> RoadLocationHub:
    """De gedeelde hub."""
    if DATA_HUB not in hass.data:
        hass.data[DATA_HUB] = RoadLocationHub(hass, api)
    return hass.data[DATA_HUB]


class RoadLocationHub:
    """Haalt alle ingestelde laadpalen tegelijk op."""

    def __init__(self, hass: HomeAssistant, api: RoadApiClient) -> None:
        """Initialiseer de hub."""
        self._hass = hass
        self._api = api
        self._task: asyncio.Task[dict[str, Any]] | None = None
        self._asked: set[str] = set()
        self._waiting: set[str] = set()
        self._finished_at = 0.0

    async def async_get(self, location_id: str) -> dict[str, Any]:
        """Actuele data van één laadpaal."""
        if not self._can_share(location_id):
            self._asked = self._configured_ids() | {location_id}
            # Vóór het starten: de taak kan meteen al klaar zijn.
            self._waiting = {location_id}
            self._task = self._hass.async_create_background_task(
                self._async_fetch(sorted(self._asked)), f"{DOMAIN} ophalen"
            )
        self._waiting.add(location_id)
        assert self._task is not None
        # shield: stopt één paal met wachten, dan gaat het verzoek gewoon door.
        return parse_location(location_id, await asyncio.shield(self._task))

    def _can_share(self, location_id: str) -> bool:
        if self._task is None or location_id not in self._asked:
            return False
        if not self._task.done():
            return True
        if self._task.cancelled():
            return False
        return self._hass.loop.time() - self._finished_at < REUSE_SECONDS

    def _configured_ids(self) -> set[str]:
        return {
            entry.data[CONF_LOCATION_ID]
            for entry in self._hass.config_entries.async_entries(DOMAIN)
            if entry.disabled_by is None
            and not is_chargemap(entry.data[CONF_LOCATION_ID])
        }

    async def _async_fetch(self, location_ids: list[str]) -> dict[str, Any]:
        try:
            locations = await self._api.async_get_locations(location_ids)
        finally:
            self._finished_at = self._hass.loop.time()
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            if (
                entry.state is ConfigEntryState.LOADED
                and entry.data[CONF_LOCATION_ID] in locations
                and entry.data[CONF_LOCATION_ID] not in self._waiting
            ):
                entry.runtime_data.coordinator.async_accept(locations)
        return locations
