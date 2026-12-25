"""Setup + service tests: entry brings up cover + battery; set_position drives the client."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import InvalidData
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from smartblinds_ble.tilt import PositionVerificationPending

from custom_components.smartblinds_ble.const import (
    CONF_ADDRESS,
    CONF_AUTOMATION_SPEED,
    CONF_KEY,
    DOMAIN,
)

from .doubles import FakeTiltClient, make_status

ADDRESS = "AA:BB:CC:DD:EE:01"
KEY_HEX = bytes(range(32)).hex()
_CLIENT = "custom_components.smartblinds_ble.coordinator.TiltShadeClient"


def _entry(**options: int) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        title="Office Left",
        data={CONF_ADDRESS: ADDRESS, CONF_KEY: KEY_HEX},
        options=options,
    )


async def test_setup_creates_cover_and_battery(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(_CLIENT, return_value=FakeTiltClient(position=30, battery=66)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    cover = hass.states.get("cover.office_left")
    assert cover is not None
    assert cover.attributes["current_position"] == 30

    battery = hass.states.get("sensor.office_left_battery")
    assert battery is not None
    assert battery.state == "66"


async def test_set_position_service_moves_shade(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    fake = FakeTiltClient(position=0, battery=90)
    with patch(_CLIENT, return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await hass.services.async_call(
            "cover",
            "set_cover_position",
            {"entity_id": "cover.office_left", "position": 80},
            blocking=True,
        )
        await hass.async_block_till_done()

    assert fake.set_position_calls == 1
    assert hass.states.get("cover.office_left").attributes["current_position"] == 80


async def test_travelling_shade_converges_after_a_delayed_reread(hass: HomeAssistant) -> None:
    # The write returns while the motor is still moving, so the first state is
    # mid-travel; a single scheduled re-read must catch up without waiting for
    # the 30-minute poll.
    entry = _entry()
    entry.add_to_hass(hass)
    fake = FakeTiltClient(position=0, battery=90, travel_fraction=0.4)
    with patch(_CLIENT, return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await hass.services.async_call(
            "cover",
            "set_cover_position",
            {"entity_id": "cover.office_left", "position": 100},
            blocking=True,
        )
        await hass.async_block_till_done()

        assert hass.states.get("cover.office_left").attributes["current_position"] == 40

        fake.finish_travel()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=45))
        await hass.async_block_till_done()

    assert hass.states.get("cover.office_left").attributes["current_position"] == 100
    assert fake.set_position_calls == 1  # converged by reading, never by resending


async def test_stuck_shade_fails_the_action(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    fake = FakeTiltClient(
        position=20,
        battery=90,
        set_error=PositionVerificationPending("did not move", make_status(20, 90)),
    )
    with patch(_CLIENT, return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        with pytest.raises(HomeAssistantError, match="did not move toward 100%"):
            await hass.services.async_call(
                "cover",
                "set_cover_position",
                {"entity_id": "cover.office_left", "position": 100},
                blocking=True,
            )
        await hass.async_block_till_done()

    # Still reporting where the shade actually is, not the requested target.
    assert hass.states.get("cover.office_left").attributes["current_position"] == 20


@pytest.mark.parametrize(
    ("options", "by_user", "expected"),
    [
        ({CONF_AUTOMATION_SPEED: 30}, False, 30),
        ({CONF_AUTOMATION_SPEED: 30}, True, 100),
        ({}, False, 100),
    ],
)
@pytest.mark.parametrize(
    ("service", "data"),
    [("set_cover_position", {"position": 80}), ("open_cover", {}), ("close_cover", {})],
)
async def test_only_automated_moves_use_the_automation_speed(
    hass: HomeAssistant, hass_admin_user, options, by_user, expected, service, data
) -> None:
    entry = _entry(**options)
    entry.add_to_hass(hass)
    fake = FakeTiltClient(position=50)
    with patch(_CLIENT, return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await hass.services.async_call(
            "cover",
            service,
            {"entity_id": "cover.office_left", **data},
            blocking=True,
            context=Context(user_id=hass_admin_user.id if by_user else None),
        )
    assert fake.last_speed == expected


async def test_slow_shade_is_reread_until_it_arrives(hass: HomeAssistant, freezer) -> None:
    entry = _entry(**{CONF_AUTOMATION_SPEED: 10})
    entry.add_to_hass(hass)
    fake = FakeTiltClient(position=0, travel_fraction=0.2)
    with patch(_CLIENT, return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await hass.services.async_call(
            "cover", "open_cover", {"entity_id": "cover.office_left"}, blocking=True
        )
        for position in (60, 100):
            fake._position = position
            freezer.tick(timedelta(seconds=31))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            state = hass.states.get("cover.office_left")
            assert state.attributes["current_position"] == position

        # Arrived, so the extra reads stop.
        reads = fake.read_status_calls
        freezer.tick(timedelta(seconds=31))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert fake.read_status_calls == reads


async def test_options_flow_saves_a_valid_speed(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(_CLIENT, return_value=FakeTiltClient()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        form = await hass.config_entries.options.async_init(entry.entry_id)
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                form["flow_id"], {CONF_AUTOMATION_SPEED: 0}
            )
        await hass.config_entries.options.async_configure(
            form["flow_id"], {CONF_AUTOMATION_SPEED: 30}
        )
    assert entry.options == {CONF_AUTOMATION_SPEED: 30}
