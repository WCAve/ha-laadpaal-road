"""Volgen van een laadpaal terwijl je erheen rijdt."""

from datetime import timedelta

import pytest
from homeassistant.core import Context
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.road_ev import trip as trip_module

from .conftest import socket
from .test_integration import bell_on, poll, settle

TAP = "sensor.tap"
OPTIONS = {"notify_targets": ["mobile_app_phone"], "session_entity": TAP}
FULL = "⛔ A is bezet"


def code(number):
    return f"NL*TST*E000001*{number}"


def session(hass, outlet=None, number="1"):
    if outlet is None:
        hass.states.async_set(TAP, "Not charging", {"active_sessions": 0})
    else:
        hass.states.async_set(
            TAP, "ONGOING", {"outlet_name": outlet, "session_id": number}
        )


@pytest.fixture
async def phone(hass_ready, monkeypatch):
    """Telefoon, sessie-sensor en geen echte halve minuut wachten."""
    monkeypatch.setattr(trip_module, "TRIP_SECOND_LOOK", 0)
    assert await async_setup_component(hass_ready, "homeassistant", {})
    session(hass_ready)
    return async_mock_service(hass_ready, "notify", "mobile_app_phone")


@pytest.fixture
def refresh(hass_ready, phone):
    """Laat het verversen van de sessie-sensor iets opleveren."""
    looks = []
    results = {}

    async def _update(call):
        looks.append(call.data["entity_id"])
        if len(looks) in results:
            session(hass_ready, *results[len(looks)])

    hass_ready.services.async_register("homeassistant", "update_entity", _update)
    return looks, results


async def tap(hass, entity_id="sensor.a", user="ik"):
    hass.bus.async_fire(
        "android.navigation_started",
        {"entity_id": entity_id},
        context=Context(user_id=user),
    )
    await settle(hass)


def main_sensor(hass, name):
    return next(
        s.entity_id
        for s in hass.states.async_all("sensor")
        if "vrije_plekken" in s.attributes and s.name == name
    )


def titles(calls):
    return [c.data.get("title") or c.data["message"] for c in calls]


async def test_taken_on_the_way_points_to_nearest_free(
    hass, api, add_charger, phone, refresh
):
    api.add("a", socket(1), socket(2, free=False))
    api.add("b", socket(1))
    api.add("c", socket(1))
    api.locations["b"]["geoLocation"] = {"coordinates": [5.1, 52.0]}
    api.locations["c"]["geoLocation"] = {"coordinates": [5.0, 52.002]}
    entry = await add_charger("a", **OPTIONS)
    await add_charger("b")
    await add_charger("c")
    await tap(hass, main_sensor(hass, "A"))
    assert not phone
    api.add("a", socket(1, free=False), socket(2, free=False))
    await poll(hass, entry)
    assert titles(phone) == [FULL]
    assert phone[0].data["message"] == (
        "Wel plek: C, 223 m verderop (1 van de 1 vrij)."
    )
    data = phone[0].data["data"]
    assert data["car_ui"] is True  # ook zonder de Android Auto optie
    assert "52.002,5.0" in data["clickAction"]
    assert [a["title"] for a in data["actions"]] == ["Naar C", "Stop"]
    assert refresh[0] == [[TAP], [TAP]]
    await poll(hass, entry)
    assert len(phone) == 1
    api.add("a", socket(1), socket(2, free=False))
    await poll(hass, entry)
    assert titles(phone) == [FULL, "🔌 A is vrij"]


@pytest.mark.parametrize("look", [1, 2])
async def test_no_message_when_you_plug_in_yourself(
    hass, api, add_charger, phone, refresh, look
):
    looks, results = refresh
    results[look] = (code(1),)
    api.add("a", socket(1))
    entry = await add_charger("a", **OPTIONS)
    await tap(hass, main_sensor(hass, "A"))
    api.add("a", socket(1, free=False))
    await poll(hass, entry)
    assert len(looks) == look
    assert not phone
    assert not entry.runtime_data.trip.active


async def test_late_session_removes_the_message(hass, api, add_charger, phone, refresh):
    api.add("a", socket(1))
    entry = await add_charger("a", **OPTIONS)
    await tap(hass, main_sensor(hass, "A"))
    api.add("a", socket(1, free=False))
    await poll(hass, entry)
    session(hass, code(1))
    await settle(hass)
    assert titles(phone) == [FULL, "clear_notification"]
    assert phone[0].data["data"]["tag"] == phone[1].data["data"]["tag"]
    assert not entry.runtime_data.trip.active


async def test_session_of_previous_charger_does_not_count(
    hass, api, add_charger, phone, refresh
):
    session(hass, "NL*XXX*E999999*1", "oud")
    api.add("a", socket(1))
    entry = await add_charger("a", **OPTIONS)
    await tap(hass, main_sensor(hass, "A"))
    api.add("a", socket(1, free=False))
    await poll(hass, entry)
    assert titles(phone) == [FULL]
    session(hass, "NL*XXX*E888888*1", "nieuw")
    await settle(hass)
    assert not entry.runtime_data.trip.active


async def test_already_full_and_borrowed_settings(
    hass, api, add_charger, phone, refresh
):
    api.add("a", socket(1, free=False))
    api.add("b", socket(1, free=False))
    entry = await add_charger("a")
    await add_charger("b", **OPTIONS)
    await tap(hass, main_sensor(hass, "A"))
    assert titles(phone) == [FULL]
    assert phone[0].data["message"] == "Ook bij je andere laadpalen is geen plek."
    assert refresh[0] == [[TAP]]  # geen tweede blik nodig
    assert not entry.options


async def test_new_destination_moves_the_trip(hass, api, add_charger, phone, refresh):
    api.add("a", socket(1))
    api.add("b", socket(1))
    a, b = await add_charger("a", **OPTIONS), await add_charger("b")
    await tap(hass, main_sensor(hass, "A"))
    await tap(hass, main_sensor(hass, "B"), user="iemand anders")
    assert a.runtime_data.trip.active and b.runtime_data.trip.active
    await tap(hass, main_sensor(hass, "B"))
    assert not a.runtime_data.trip.active
    assert b.runtime_data.trip.active
    await tap(hass, "zone.home")
    assert not b.runtime_data.trip.active


async def test_trip_ends_by_stop_time_and_unload(
    hass, api, add_charger, phone, refresh
):
    api.add("a", socket(1))
    entry = await add_charger("a", **OPTIONS)
    sensor = main_sensor(hass, "A")
    trip = entry.runtime_data.trip
    await tap(hass, sensor)
    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": f"ROAD_EV_TRIP_STOP_{entry.entry_id}"},
    )
    await settle(hass)
    assert not trip.active
    await tap(hass, sensor)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=2, seconds=1))
    await settle(hass)
    assert not trip.active
    await tap(hass, sensor)
    await hass.config_entries.async_unload(entry.entry_id)
    assert not trip.active
    assert not phone


async def test_can_be_turned_off(hass, api, add_charger, phone, refresh):
    api.add("a", socket(1, free=False))
    entry = await add_charger("a", trip_watch=False, **OPTIONS)
    await tap(hass, main_sensor(hass, "A"))
    assert not entry.runtime_data.trip.active
    assert not phone


async def test_bell_and_trip_do_not_repeat_each_other(
    hass, api, add_charger, phone, refresh
):
    api.add("a", socket(1))
    entry = await add_charger("a", **OPTIONS)
    await bell_on(hass)
    await tap(hass, main_sensor(hass, "A"))
    api.add("a", socket(1, free=False))
    await poll(hass, entry)
    assert titles(phone) == ["🔌 A is vrij", FULL]
    await bell_on(hass)
    api.add("a", socket(1))
    await poll(hass, entry)
    assert titles(phone)[2:] == ["🔌 A is vrij"]


async def test_without_session_sensor(hass, api, add_charger, phone, refresh):
    api.add("a", socket(1))
    entry = await add_charger("a", notify_targets=["mobile_app_phone"])
    await tap(hass, main_sensor(hass, "A"))
    api.add("a", socket(1, free=False))
    await poll(hass, entry)
    assert titles(phone) == [FULL]
    assert phone[0].data["message"] == "Er is geen socket meer vrij."
    assert not refresh[0]
