"""Statistieken schrijven via de echte recorder."""

from datetime import timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.road_ev.own_stats import mine_statistic_id

from .conftest import socket

SESSION = "sensor.sessie"


async def test_hours_without_history_are_left_alone(hass, api, add_charger, freezer):
    """Een herstart mag oude uren niet op 0 zetten als de geschiedenis weg is."""
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    freezer.move_to(start)
    api.add("a", socket(1, free=False))
    entry = await add_charger("a", session_entity=SESSION)
    hass.states.async_set(SESSION, "ONGOING", {"outlet_name": "TST-E000001-1"})
    await async_wait_recording_done(hass)

    # "Vrije sockets" heeft ook statistiek van gisteren, de geschiedenis niet.
    old = start - timedelta(days=1)
    stats = entry.runtime_data.own_stats
    async_import_statistics(
        hass,
        {
            **stats._metadata("sensor.a_vrije_sockets", None),
            "source": "recorder",
        },
        [{"start": hour, "mean": 0.0} for hour in (old, start)],
    )
    await async_wait_recording_done(hass)

    freezer.move_to(start + timedelta(hours=1, minutes=15))
    await stats.async_update(full=True)
    await async_wait_recording_done(hass)

    stat_id = mine_statistic_id(entry.entry_id)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, old, None, {stat_id}, "hour", None, {"mean"}
    )
    means = {row["start"]: row["mean"] for row in found.get(stat_id, [])}
    assert old.timestamp() not in means
    assert means.get(start.timestamp(), 0) > 0.9
