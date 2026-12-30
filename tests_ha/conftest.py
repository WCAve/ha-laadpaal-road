"""Opzet voor tests met een echte (kale) Home Assistant."""

import copy

import pytest
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.road_ev.api import RoadApiClient, RoadConnectionError


def socket(number, free=True, price=0.5):
    """Eén socket zoals de API hem geeft."""
    return {
        "evseId": f"NL*TST*E000001*{number}",
        "status": "AVAILABLE" if free else "CHARGING",
        "maxPower": 11,
        "connectors": [
            {
                "tariff": {
                    "elements": [
                        {"priceComponents": [{"type": "ENERGY", "price": price}]}
                    ]
                }
            }
        ],
    }


class FakeApi:
    """Vervangt het netwerk."""

    def __init__(self):
        self.locations = {}
        self.calls = []
        self.down = False

    def add(self, location_id, *sockets):
        self.locations[location_id] = {
            "id": location_id,
            "geoLocation": {"coordinates": [5.0, 52.0]},
            "evses": list(sockets),
        }

    async def get(self, _client, ids):
        self.calls.append(sorted(ids))
        if self.down:
            raise RoadConnectionError("plat")
        return copy.deepcopy({i: self.locations[i] for i in ids if i in self.locations})


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()

    async def get(client, ids):
        return await fake.get(client, ids)

    monkeypatch.setattr(RoadApiClient, "async_get_locations", get)
    return fake


@pytest.fixture
def mock_bluetooth_adapters():
    """Bluetooth speelt hier niet mee; de standaard-mock breekt per versie."""


@pytest.fixture(autouse=True)
def verify_cleanup():
    """De standaardcontrole struikelt in HA 2025.1 over een thread van pycares."""


@pytest.fixture(autouse=True)  # autouse: de recorder moet vóór hass komen
async def hass_ready(recorder_mock, enable_custom_integrations, hass, monkeypatch):
    """HA met recorder; de webserver en frontend zijn hier niet nodig."""
    hass.config.components.update({"frontend", "http"})
    monkeypatch.setattr(
        "custom_components.road_ev._async_register_card", _no_card, raising=True
    )
    assert await async_setup_component(hass, "persistent_notification", {})
    return hass


async def _no_card(_hass):
    return None


@pytest.fixture
def add_charger(hass_ready):
    """Voeg een laadpaal toe en zet hem op."""

    async def _add(location_id, setup=True, **options):
        entry = MockConfigEntry(
            domain="road_ev",
            title=location_id.title(),
            unique_id=location_id,
            data={"location_id": location_id, "name": location_id},
            options=options,
        )
        entry.add_to_hass(hass_ready)
        if setup:
            await hass_ready.config_entries.async_setup(entry.entry_id)
            await hass_ready.async_block_till_done()
        return entry

    return _add
