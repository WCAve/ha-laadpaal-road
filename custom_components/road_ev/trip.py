"""Rit: houdt een laadpaal in de gaten terwijl je erheen rijdt.

* Tik je in Android Auto op een laadpaal, dan stuurt de Home Assistant app het
  event `android.navigation_started`. Vanaf dan volgen we die paal.
* Raakt de laatste plek bezet (of was hij al vol), dan krijg je een melding met
  de dichtstbijzijnde andere paal van jou waar wel plek is. Komt er weer plek,
  dan hoor je dat ook.
* Bezette je hem zelf? Dat zien we aan de sessie-sensor. Die verversen we zodra
  de paal vol raakt, en na TRIP_SECOND_LOOK nog een keer. Pas als er dan geen
  sessie van jou is, komt de melding.
* De rit stopt als je ergens een laadsessie start, een andere bestemming kiest,
  op "Stop" drukt, of na TRIP_MAX.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.location import distance

from .const import (
    ACTION_TRIP_STOP_PREFIX,
    CONF_NOTIFY_TARGETS,
    CONF_SESSION_ENTITY,
    CONF_TRIP_WATCH,
    DOMAIN,
    EVENT_NAVIGATION_STARTED,
    TRIP_MAX,
    TRIP_SECOND_LOOK,
    TRIP_SESSION_TIMEOUT,
)
from .data import coordinates, evses, format_distance, free_count
from .own_sessions import INACTIVE_SESSION_STATES, match_socket
from .watcher import EVENT_MOBILE_APP_ACTION, RoadWatcher

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import RoadDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

TAG_SUFFIX = "_rit"


class RoadTrip:
    """De rit naar één laadpaal."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: RoadDataUpdateCoordinator,
        watcher: RoadWatcher,
    ) -> None:
        """Initialiseer (nog niet actief, zie async_start)."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.watcher = watcher

        self.started_at: datetime | None = None
        self.told_full = False
        self._user_id: str | None = None
        self._start_session: tuple[str, str] | None = None
        self._check: asyncio.Task[None] | None = None
        self._unsubs: list[CALLBACK_TYPE] = []

    @callback
    def async_start(self) -> None:
        """Begin met luisteren naar gestarte navigatie."""
        for event, handler in (
            (EVENT_NAVIGATION_STARTED, self._handle_navigation),
            (EVENT_MOBILE_APP_ACTION, self._handle_notification_action),
        ):
            self.entry.async_on_unload(self.hass.bus.async_listen(event, handler))
        self.entry.async_on_unload(
            self.coordinator.async_add_listener(self._handle_update)
        )
        self.entry.async_on_unload(self._end)

    # --------------------------------------------------------------- helpers

    @property
    def active(self) -> bool:
        """Ben je onderweg naar deze paal?"""
        return self.started_at is not None

    def _others(self) -> list[RoadWatcher]:
        return self.watcher.other_watchers()

    def _option(self, key: str) -> Any:
        """Eigen instelling, of anders die van een andere laadpaal van jou."""
        for watcher in (self.watcher, *self._others()):
            if value := watcher.options.get(key):
                return value
        return None

    def _session(self) -> tuple[str, str] | None:
        """(outlet, sessie-id) van je lopende laadsessie, of None."""
        entity_id = self._option(CONF_SESSION_ENTITY)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state.strip().lower() in INACTIVE_SESSION_STATES:
            return None
        outlet = state.attributes.get("outlet_name")
        if not outlet:
            return None
        return str(outlet), str(state.attributes.get("session_id"))

    def _arrived(self) -> bool:
        """Is er sinds je vertrek een sessie begonnen, of sta je al hier?

        De sessie van je vorige laadpaal kan nog even blijven staan; die telt
        niet, tenzij hij van deze paal is.
        """
        session = self._session()
        if session is None:
            return False
        here = match_socket(session[0], evses(self.coordinator.data)) is not None
        return here or session != self._start_session

    async def _async_refresh_session(self) -> None:
        entity_id = self._option(CONF_SESSION_ENTITY)
        if not entity_id:
            return
        try:
            async with asyncio.timeout(TRIP_SESSION_TIMEOUT):
                await self.hass.services.async_call(
                    "homeassistant",
                    "update_entity",
                    {"entity_id": [entity_id]},
                    blocking=True,
                )
        except Exception as err:  # zonder verse sessie gaan we door met wat er staat
            _LOGGER.debug("%s: %s niet ververst: %s", self.entry.title, entity_id, err)

    # ----------------------------------------------------------- begin / einde

    @callback
    def _handle_navigation(self, event: Event) -> None:
        user_id = event.context.user_id
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"road_{self.coordinator.location_id}_availability"
        )
        if entity_id is None or event.data.get("entity_id") != entity_id:
            # Een andere bestemming, van dezelfde persoon: deze rit is voorbij.
            if self.active and user_id == self._user_id:
                self._finish("andere bestemming")
            return
        if not self.watcher.options[CONF_TRIP_WATCH]:
            return
        self._begin(user_id)

    @callback
    def _begin(self, user_id: str | None) -> None:
        self._end()
        _LOGGER.debug("%s: rit begonnen", self.entry.title)
        self.started_at = dt_util.utcnow()
        self.watcher.on_the_way = True
        self._user_id = user_id
        self._start_session = self._session()
        self._unsubs.append(async_call_later(self.hass, TRIP_MAX, self._handle_max))
        if session_entity := self._option(CONF_SESSION_ENTITY):
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [session_entity], self._handle_session
                )
            )
        # Al vol bij vertrek: dan ben jij het niet, dus meteen melden.
        self._look(second_look=False)

    @callback
    def _end(self) -> None:
        """Stop met volgen."""
        while self._unsubs:
            self._unsubs.pop()()
        self._cancel_check()
        self.started_at = None
        self.told_full = False
        self.watcher.on_the_way = False

    @callback
    def _finish(self, reason: str) -> None:
        """Stop met volgen en haal een achterhaalde melding weg."""
        _LOGGER.debug("%s: rit voorbij (%s)", self.entry.title, reason)
        clear = self.told_full
        self._end()
        if clear:
            self.entry.async_create_background_task(
                self.hass,
                self.watcher.async_clear(
                    self._option(CONF_NOTIFY_TARGETS), tag_suffix=TAG_SUFFIX
                ),
                f"{DOMAIN} trip clear notification",
            )

    @callback
    def _handle_max(self, _now: datetime) -> None:
        _LOGGER.debug("%s: rit voorbij (te lang geleden)", self.entry.title)
        self._end()

    @callback
    def _handle_session(self, _event: Event) -> None:
        if self.active and self._arrived():
            self._finish("laadsessie begonnen")

    @callback
    def _handle_notification_action(self, event: Event) -> None:
        action = f"{ACTION_TRIP_STOP_PREFIX}{self.entry.entry_id}"
        if self.active and event.data.get("action") == action:
            self._finish("gestopt")

    # ------------------------------------------------------------- in de gaten

    @callback
    def _cancel_check(self) -> None:
        if self._check:
            self._check.cancel()
            self._check = None

    @callback
    def _handle_update(self) -> None:
        self._look(second_look=True)

    @callback
    def _look(self, *, second_look: bool) -> None:
        """Vergelijk de paal met wat je al weet."""
        free = self.watcher.free
        if not self.active or free is None:
            return
        if free > 0:
            self._cancel_check()
            if self.told_full:
                self.told_full = False
                # Stond de bel ook aan, dan heeft die het net al gemeld.
                if not self.watcher.notified:
                    title, message = self.watcher.free_message()
                    self._send(title, message)
            return
        if self.told_full or self._check:
            return
        self._check = self.entry.async_create_background_task(
            self.hass, self._async_check_full(second_look), f"{DOMAIN} trip check"
        )

    async def _async_check_full(self, second_look: bool) -> None:
        """De paal is vol: ben jij dat, of iemand anders?"""
        await self._async_refresh_session()
        if second_look and not self._arrived() and self._option(CONF_SESSION_ENTITY):
            await asyncio.sleep(TRIP_SECOND_LOOK)
            await self._async_refresh_session()
        self._check = None
        if not self.active:
            return
        if self._arrived():
            self._finish("laadsessie begonnen")
            return
        self.told_full = True
        title, message = self._full_message()
        self._send(title, message)

    def _alternative(self) -> tuple[RoadWatcher, float] | None:
        """Dichtstbijzijnde andere paal met plek, en de afstand in meters."""
        here = coordinates(self.coordinator.data)
        if here is None:
            return None
        options: list[tuple[float, RoadWatcher]] = []
        for other in self._others():
            there = coordinates(other.coordinator.data)
            if other.free and there:
                meters = distance(*here, *there)
                if meters is not None:
                    options.append((meters, other))
        if not options:
            return None
        meters, other = min(options, key=lambda option: option[0])
        return other, meters

    def _full_message(self) -> tuple[str, str]:
        title = f"⛔ {self.watcher.name} is bezet"
        if alternative := self._alternative():
            other, meters = alternative
            data = other.coordinator.data
            message = (
                f"Wel plek: {other.name.strip()}, {format_distance(meters)} verderop "
                f"({free_count(data)} van de {len(evses(data))} vrij)."
            )
        elif self._others():
            message = "Ook bij je andere laadpalen is geen plek."
        else:
            message = "Er is geen socket meer vrij."
        return title, message

    @callback
    def _send(self, title: str, message: str) -> None:
        actions: list[dict[str, str]] = []
        url: str | None = None
        if self.told_full and (alternative := self._alternative()):
            other = alternative[0]
            url = other.maps_url
            if url:
                actions.append(
                    {
                        "action": "URI",
                        "title": f"Naar {other.name.strip()}",
                        "uri": url,
                    }
                )
        actions.append(
            {
                "action": f"{ACTION_TRIP_STOP_PREFIX}{self.entry.entry_id}",
                "title": "Stop",
            }
        )
        self.entry.async_create_background_task(
            self.hass,
            self.watcher.async_send(
                title,
                message,
                stop_button=False,
                car=True,
                force_car=True,
                tag_suffix=TAG_SUFFIX,
                fallback=True,
                targets=self._option(CONF_NOTIFY_TARGETS),
                actions=actions,
                url=url,
            ),
            f"{DOMAIN} trip notification",
        )
