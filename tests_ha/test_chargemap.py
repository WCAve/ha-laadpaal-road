"""Laadpalen via Chargemap."""

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.road_ev.chargemap import location_id_from_input, to_road

from .conftest import socket

BASE = "https://map.chargemap.com/"
POOL = {
    "id": 42,
    "street_name": "Plein 1 ",
    "city": "Utrecht",
    "coordinates": {"lat": 52.1, "lon": 5.1},
    "network": {"name": "Avia"},
}


def stations(*statuses):
    """Antwoord met één paal; nummers lopen af, dus sorteren is nodig."""
    return {
        "count": 1,
        "stations": [
            {
                "evses": [
                    {
                        "connectors": [
                            {
                                "id": 100 + i,
                                "power": 11,
                                "remote_identifier": f"NLTST-{len(statuses) - i}",
                                "realtime_status": status,
                            }
                        ]
                    }
                    for i, status in enumerate(statuses)
                ]
            }
        ],
    }


def mock_pool(aioclient_mock, *statuses):
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{BASE}community-pools/pools/42", json=POOL)
    aioclient_mock.get(
        f"{BASE}community/pool/42/stations.json", json=stations(*statuses)
    )


async def add(hass, **values):
    flow = hass.config_entries.flow
    result = await flow.async_init("road_ev", context={"source": "user"})
    result = await flow.async_configure(
        result["flow_id"], {"next_step_id": "chargemap"}
    )
    result = await flow.async_configure(
        result["flow_id"], {"status_swapped": False, **values}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


def test_number_or_link():
    assert location_id_from_input(" 42 ") == "chargemap:42"
    assert location_id_from_input("https://x.test/map?pool_id=42&a=1") == "chargemap:42"
    assert location_id_from_input("NL:EFL:42") is None


@pytest.mark.parametrize(
    ("swapped", "expected"),
    [
        (False, ["AVAILABLE", "OCCUPIED", "OUTOFORDER", "UNKNOWN"]),
        (True, ["OCCUPIED", "OCCUPIED", "AVAILABLE", "UNKNOWN"]),
    ],
)
def test_statuses(swapped, expected):
    answer = stations("IETS_NIEUWS", "OUT_OF_ORDER", "UNAVAILABLE", "AVAILABLE")
    location = to_road("chargemap:42", POOL, answer, swapped)
    assert [e["status"] for e in location["evses"]] == expected


async def test_add_and_poll(hass, api, add_charger, aioclient_mock):
    api.add("a", socket(1))
    road = await add_charger("a")
    mock_pool(aioclient_mock, "AVAILABLE", "OUT_OF_ORDER", "OUT_OF_ORDER")
    result = await add(hass, location_id="42", status_swapped=True)
    assert result["type"] == "create_entry"
    assert result["title"] == "Plein 1, Utrecht"
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED

    free = "sensor.plein_1_utrecht_vrije_sockets"
    assert hass.states.get(free).state == "2"
    mock_pool(aioclient_mock, "AVAILABLE", "AVAILABLE", "OUT_OF_ORDER")
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(free).state == "1"

    # Road krijgt het Chargemap-nummer nooit te zien, en blijft los werken.
    hass.data["road_ev_hub"]._finished_at = -1000
    await road.runtime_data.coordinator.async_refresh()
    assert all(call == ["a"] for call in api.calls)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{BASE}community/pool/42/stations.json", status=500)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(free).state == "unavailable"
    assert hass.states.get("binary_sensor.a_vrij").state == "on"

    result = await add(hass, location_id="42")
    assert result["reason"] == "already_configured"


async def test_errors_when_adding(hass, aioclient_mock):
    result = await add(hass, location_id="abc")
    assert result["errors"] == {"location_id": "invalid_chargemap"}

    async def retry():
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {"location_id": "42", "status_swapped": False}
        )

    pool = f"{BASE}community-pools/pools/42"
    for status, errors in (
        (404, {"location_id": "invalid_chargemap"}),
        (403, {"base": "cannot_connect_chargemap"}),
    ):
        aioclient_mock.clear_requests()
        aioclient_mock.get(pool, status=status)
        assert (await retry())["errors"] == errors

    aioclient_mock.clear_requests()
    aioclient_mock.get(pool, json=POOL)
    aioclient_mock.get(f"{BASE}community/pool/42/stations.json", json={"x": 1})
    assert (await retry())["errors"] == {"base": "cannot_connect_chargemap"}

    mock_pool(aioclient_mock, "AVAILABLE")
    assert (await retry())["type"] == "create_entry"
    await hass.async_block_till_done(wait_background_tasks=True)
