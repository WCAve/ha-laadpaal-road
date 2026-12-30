"""DataUpdateCoordinator: haalt de laadpaaldata op."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    RoadApiError,
    RoadFormatError,
    RoadLocationNotFoundError,
    parse_location,
)
from .chargemap import ChargemapSource
from .const import (
    CHARGEMAP_SCAN_INTERVAL,
    CONF_LOCATION_ID,
    DOMAIN,
    SCAN_INTERVAL,
    UNREACHABLE_REPAIR_AFTER,
)
from .hub import RoadLocationHub

if TYPE_CHECKING:
    from . import RoadConfigEntry

_LOGGER = logging.getLogger(__name__)

# Reparatiemeldingen (Instellingen > Systeem > Reparaties)
ISSUE_UNREACHABLE = "api_unreachable"
ISSUE_API_CHANGED = "api_changed"
ISSUE_LOCATION_GONE = "location_gone"

DATA_PROBLEMS = f"{DOMAIN}_problems"


@dataclass
class ApiProblems:
    """Welke laadpalen (entry_id) nu last hebben van de API.

    Gedeeld door alle palen, zodat een werkende paal de reparatiemelding van
    een andere niet weghaalt. Staat in hass.data en niet in de coordinator: die
    is nieuw bij elke poging als de API al plat ligt terwijl HA opstart.
    """

    unreachable: dict[str, datetime] = field(default_factory=dict)
    changed: dict[str, str] = field(default_factory=dict)


@callback
def async_problems(hass: HomeAssistant) -> ApiProblems:
    """De gedeelde lijst met problemen."""
    return hass.data.setdefault(DATA_PROBLEMS, ApiProblems())


@callback
def async_update_shared_issues(hass: HomeAssistant) -> None:
    """Zet de gedeelde reparatiemeldingen aan of uit."""
    problems = async_problems(hass)
    for affected in (problems.unreachable, problems.changed):
        for entry_id in list(affected):
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is None or entry.disabled_by is not None:
                del affected[entry_id]

    since = min(problems.unreachable.values(), default=None)
    if since and dt_util.utcnow() - since >= UNREACHABLE_REPAIR_AFTER:
        _create_issue(
            hass,
            ISSUE_UNREACHABLE,
            ISSUE_UNREACHABLE,
            ir.IssueSeverity.WARNING,
            {"since": dt_util.as_local(since).strftime("%H:%M")},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_UNREACHABLE)

    if problems.changed:
        _create_issue(
            hass,
            ISSUE_API_CHANGED,
            ISSUE_API_CHANGED,
            ir.IssueSeverity.ERROR,
            {"error": next(iter(problems.changed.values()))},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_API_CHANGED)


def _create_issue(
    hass: HomeAssistant,
    issue_id: str,
    translation_key: str,
    severity: ir.IssueSeverity,
    placeholders: dict[str, str],
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=severity,
        translation_key=translation_key,
        translation_placeholders=placeholders,
        learn_more_url="https://github.com/WCAve/ha-laadpaal-road",
    )


def location_gone_issue_id(entry_id: str) -> str:
    """Issue-id voor "deze laadpaal bestaat niet meer" (per laadpaal)."""
    return f"{ISSUE_LOCATION_GONE}_{entry_id}"


class RoadDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Houdt elke minuut de status van één laadlocatie bij (zie hub.py)."""

    config_entry: RoadConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: RoadConfigEntry,
        source: RoadLocationHub | ChargemapSource,
    ) -> None:
        """Initialiseer de coordinator."""
        self.source = source
        self.location_id: str = entry.data[CONF_LOCATION_ID]
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{self.location_id}",
            update_interval=CHARGEMAP_SCAN_INTERVAL
            if isinstance(source, ChargemapSource)
            else SCAN_INTERVAL,
            always_update=False,
        )

    @property
    def failing_since(self) -> datetime | None:
        """Sinds wanneer de API voor deze paal onbereikbaar is."""
        return async_problems(self.hass).unreachable.get(self.config_entry.entry_id)

    async def _async_update_data(self) -> dict[str, Any]:
        """Haal de volledige locatie-dictionary op (operator, geoLocation, evses)."""
        try:
            data = await self.source.async_get(self.location_id)
        except RoadLocationNotFoundError as err:
            self._set_problem()
            _create_issue(
                self.hass,
                location_gone_issue_id(self.config_entry.entry_id),
                ISSUE_LOCATION_GONE,
                ir.IssueSeverity.ERROR,
                {"name": self.config_entry.title, "location_id": self.location_id},
            )
            raise UpdateFailed(str(err)) from err
        except RoadFormatError as err:
            self._set_problem(changed=str(err))
            raise UpdateFailed(f"Onverwacht antwoord van de API: {err}") from err
        except RoadApiError as err:
            self._set_problem(unreachable=True)
            raise UpdateFailed(f"Fout tijdens ophalen van data: {err}") from err
        self._set_healthy()
        return data

    @callback
    def async_accept(self, locations: dict[str, Any]) -> None:
        """Data die een andere laadpaal al voor ons heeft opgehaald."""
        try:
            data = parse_location(self.location_id, locations)
        except RoadApiError:
            return  # de eigen poll meldt dit
        self._set_healthy()
        self.async_set_updated_data(data)

    def _set_healthy(self) -> None:
        """Alles in orde: eventuele reparatiemeldingen opruimen."""
        self._set_problem()
        ir.async_delete_issue(
            self.hass, DOMAIN, location_gone_issue_id(self.config_entry.entry_id)
        )

    def _set_problem(
        self, *, unreachable: bool = False, changed: str | None = None
    ) -> None:
        problems = async_problems(self.hass)
        entry_id = self.config_entry.entry_id
        if unreachable:
            # Of het formaat klopt weten we nu niet: `changed` blijft staan.
            problems.unreachable.setdefault(entry_id, dt_util.utcnow())
        else:
            problems.unreachable.pop(entry_id, None)
            if changed:
                problems.changed[entry_id] = changed
            else:
                problems.changed.pop(entry_id, None)
        async_update_shared_issues(self.hass)
