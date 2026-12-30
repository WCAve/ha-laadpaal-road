"""De integratie in een echte Home Assistant.  pytest"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
)

from custom_components.road_ev import coordinator as coordinator_module
from custom_components.road_ev.own_stats import all_statistic_ids

from .conftest import socket

BELL = "switch.a_laadwens"
PHONE = {"notify_targets": ["phone"]}


async def settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)


async def poll(hass, entry):
    """Eén poll, buiten het hergebruik-venster van de hub."""
    hass.data["road_ev_hub"]._finished_at = -1000
    await entry.runtime_data.coordinator.async_refresh()
    await settle(hass)


async def bell_on(hass, entity_id=BELL):
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    await settle(hass)


def is_on(hass, entity_id=BELL):
    return hass.states.get(entity_id).state == "on"


# ------------------------------------------------------------------- polling


async def test_one_request_for_all_chargers(hass, api, add_charger):
    api.add("a", socket(1))
    api.add("b", socket(1, free=False))
    first, second = await add_charger("a"), await add_charger("b")
    api.calls.clear()
    api.add("b", socket(1))
    await poll(hass, first)
    assert api.calls == [["a", "b"]]
    assert hass.states.get("binary_sensor.b_vrij").state == "on"
    assert second.runtime_data.coordinator.last_update_success


async def test_unknown_charger_does_not_break_the_rest(hass, api, add_charger):
    api.add("a", socket(1))
    gone = await add_charger("weg")
    entry = await add_charger("a")
    await poll(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert gone.state is ConfigEntryState.SETUP_RETRY
    assert ir.async_get(hass).async_get_issue(
        "road_ev", f"location_gone_{gone.entry_id}"
    )


async def test_sockets_keep_their_number(hass, api, add_charger):
    api.add("a", socket(1, free=False), socket(2), socket(10))
    entry = await add_charger("a")
    api.locations["a"]["evses"].reverse()
    await poll(hass, entry)
    states = [hass.states.get(f"sensor.a_socket_{n}").state for n in (1, 2, 3)]
    assert states == ["Bezet", "Vrij", "Vrij"]


# ------------------------------------------------------------- reparatiemeldingen


async def test_working_charger_keeps_issue_of_broken_one(hass, api, add_charger):
    api.add("a", socket(1))
    api.add("b", socket(1))
    good, bad = await add_charger("a"), await add_charger("b")

    def issue():
        return ir.async_get(hass).async_get_issue("road_ev", "api_changed")

    api.locations["b"]["evses"] = None
    await poll(hass, bad)
    assert issue()
    await poll(hass, good)
    assert issue()
    api.add("b", socket(1))
    await poll(hass, bad)
    assert not issue()


async def test_unreachable_issue_when_down_since_startup(hass, api, add_charger):
    api.down = True
    entry = await add_charger("a")
    assert entry.state is ConfigEntryState.SETUP_RETRY

    def issue():
        return ir.async_get(hass).async_get_issue("road_ev", "api_unreachable")

    assert not issue()
    later = dt_util.utcnow() + timedelta(minutes=31)
    hass.data["road_ev_hub"]._finished_at = -1000
    with patch.object(coordinator_module.dt_util, "utcnow", return_value=later):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert issue()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not issue()


# ------------------------------------------------------------------- laadwens


async def test_bell_notifies_and_turns_off(hass, api, add_charger):
    calls = async_mock_service(hass, "notify", "phone")
    api.add("a", socket(1, free=False))
    entry = await add_charger("a", **PHONE)
    await bell_on(hass)
    api.add("a", socket(1))
    await poll(hass, entry)
    assert [c.data["title"] for c in calls] == ["🔌 A is vrij"]
    assert not is_on(hass)
    api.add("a", socket(1, free=False))
    await poll(hass, entry)
    assert calls[-1].data["title"] == "⛔ A is weer bezet"


async def test_freed_during_restart_still_notifies(hass, api, add_charger):
    calls = async_mock_service(hass, "notify", "phone")
    mock_restore_cache(hass, [State(BELL, "on", {"gemeld": False})])
    hass.set_state(CoreState.starting)
    api.add("a", socket(1))
    await add_charger("a", **PHONE)
    assert is_on(hass)
    assert not calls  # meldingsdiensten bestaan nog niet
    await hass.async_start()
    await settle(hass)
    assert len(calls) == 1
    assert not is_on(hass)


async def test_no_second_message_after_restart(hass, api, add_charger):
    calls = async_mock_service(hass, "notify", "phone")
    mock_restore_cache(hass, [State(BELL, "on", {"gemeld": True})])
    api.add("a", socket(1))
    await add_charger("a", disarm_after_notify=False, **PHONE)
    await settle(hass)
    assert is_on(hass)
    assert not calls


async def test_failed_message_keeps_bells_on_and_retries(hass, api, add_charger):
    attempts = []

    async def broken(call):
        attempts.append(call)
        raise HomeAssistantError("offline")

    hass.services.async_register("notify", "phone", broken)
    api.add("a", socket(1, free=False))
    api.add("b", socket(1, free=False))
    entry = await add_charger("a", **PHONE)
    await add_charger("b", **PHONE)
    await bell_on(hass)
    await bell_on(hass, "switch.b_laadwens")
    api.add("a", socket(1))
    await poll(hass, entry)
    assert len(attempts) == 1
    assert is_on(hass) and is_on(hass, "switch.b_laadwens")

    calls = async_mock_service(hass, "notify", "phone")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await settle(hass)
    assert len(calls) == 1
    assert not is_on(hass) and not is_on(hass, "switch.b_laadwens")


async def test_turned_off_while_sending_stays_off(hass, api, add_charger):
    async def broken(_call):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": BELL}, blocking=True
        )
        raise HomeAssistantError("offline")

    hass.services.async_register("notify", "phone", broken)
    api.add("a", socket(1))
    await add_charger("a", **PHONE)
    await bell_on(hass)
    assert not is_on(hass)


async def test_without_target_message_lands_in_home_assistant(hass, api, add_charger):
    sent = async_mock_service(hass, "persistent_notification", "create")
    api.add("a", socket(1))
    await add_charger("a")
    await bell_on(hass)
    assert len(sent) == 1
    assert "nog geen meldingsdoel" in sent[0].data["message"]


# -------------------------------------------------------------------- prijzen


async def test_announced_price_is_reported_when_it_starts(
    hass, api, add_charger, freezer
):
    freezer.move_to("2026-12-01 12:00:00+00:00")
    calls = async_mock_service(hass, "notify", "phone")
    api.add("a", socket(1, price=0.4))
    entry = await add_charger("a", **PHONE)
    elements = api.locations["a"]["evses"][0]["connectors"][0]["tariff"]["elements"]
    elements.insert(
        0,
        {
            "priceComponents": [{"type": "ENERGY", "price": 0.6}],
            "restrictions": {"startDate": "2026-12-20"},
        },
    )
    await poll(hass, entry)
    assert not calls
    freezer.move_to("2026-12-20 12:00:30+00:00")
    async_fire_time_changed(hass, dt_util.utcnow())
    await settle(hass)
    assert [c.data["message"] for c in calls] == ["Prijs: €0,40/kWh → €0,60/kWh"]
    await poll(hass, entry)
    assert len(calls) == 1


async def test_other_first_socket_is_not_a_price_change(hass, api, add_charger):
    calls = async_mock_service(hass, "notify", "phone")
    api.add("a", socket(2, price=0.4))
    entry = await add_charger("a", **PHONE)
    api.add("a", socket(1, price=0.6), socket(2, price=0.4))
    await poll(hass, entry)
    assert not calls
    api.add("a", socket(1, price=0.7), socket(2, price=0.4))
    await poll(hass, entry)
    assert [c.data["message"] for c in calls] == ["Prijs: €0,60/kWh → €0,70/kWh"]


# ----------------------------------------------------------------- statistiek


async def test_removing_a_charger_clears_its_statistics(hass, api, add_charger):
    api.add("a", socket(1))
    entry = await add_charger("a")
    with patch(
        "homeassistant.components.recorder.Recorder.async_clear_statistics"
    ) as clear:
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    clear.assert_called_once_with(all_statistic_ids(entry.entry_id))


# ------------------------------------------------------------- Android Auto


async def test_only_the_main_sensor_has_coordinates(hass, api, add_charger):
    """De app wil getallen; de API levert [lon, lat]."""
    api.add("a", socket(1))
    api.locations["a"]["geoLocation"] = {"coordinates": ["5.96263", 52.19559]}
    await add_charger("a")
    located = [s for s in hass.states.async_all("sensor") if "latitude" in s.attributes]
    assert len(located) == 1
    attrs = located[0].attributes
    assert attrs["vrije_plekken"] == attrs["totale_plekken"] == 1
    assert (attrs["latitude"], attrs["longitude"]) == (52.19559, 5.96263)
    assert isinstance(attrs["latitude"], float)
    assert isinstance(attrs["longitude"], float)


@pytest.mark.parametrize(
    "geo",
    [
        None,
        {},
        {"coordinates": []},
        {"coordinates": [5.0]},
        {"coordinates": ["x", None]},
    ],
)
async def test_no_coordinates_without_a_valid_place(hass, api, add_charger, geo):
    api.add("a", socket(1))
    api.locations["a"]["geoLocation"] = geo
    await add_charger("a")
    main = [
        s for s in hass.states.async_all("sensor") if "vrije_plekken" in s.attributes
    ]
    assert len(main) == 1
    assert not {"latitude", "longitude"} & set(main[0].attributes)
