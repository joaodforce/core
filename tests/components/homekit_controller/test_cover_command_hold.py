"""LOCAL (not upstream): command hold for Aqara HomeKit window coverings."""

from collections.abc import Callable
from datetime import timedelta

from aiohomekit.model import Accessory
from aiohomekit.model.characteristics import CharacteristicsTypes
from aiohomekit.model.services import Service, ServicesTypes
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant.common import async_fire_time_changed

from homeassistant.core import HomeAssistant

from .common import setup_test_component, time_changed
from .test_cover import create_window_covering_service


def create_aqara_window_covering_service(accessory: Accessory) -> Service:
    """Define an Aqara window covering that is idle and closed."""
    info = accessory.services.first(service_type=ServicesTypes.ACCESSORY_INFORMATION)
    info[CharacteristicsTypes.MANUFACTURER].value = "Aqara"
    service = create_window_covering_service(accessory)
    service[CharacteristicsTypes.POSITION_STATE].value = 2
    return service


async def _set_position(hass: HomeAssistant, entity_id: str, position: int) -> None:
    await hass.services.async_call(
        "cover",
        "set_cover_position",
        {"entity_id": entity_id, "position": position},
        blocking=True,
    )


async def test_aqara_sends_only_the_released_position(
    hass: HomeAssistant, get_next_aid: Callable[[], int]
) -> None:
    """Test slider updates are held and only the last one is sent."""
    helper = await setup_test_component(
        hass, get_next_aid(), create_aqara_window_covering_service
    )
    for position in (30, 40, 50):
        await _set_position(hass, helper.entity_id, position)

    helper.async_assert_service_values(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_TARGET: 0}
    )
    assert hass.states.get(helper.entity_id).state == "opening"

    await time_changed(hass, 1)
    helper.async_assert_service_values(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_TARGET: 50}
    )
    assert hass.states.get(helper.entity_id).state == "opening"


async def test_aqara_waits_until_idle(
    hass: HomeAssistant,
    get_next_aid: Callable[[], int],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a command given mid-move is sent once the move has settled."""
    helper = await setup_test_component(
        hass, get_next_aid(), create_aqara_window_covering_service
    )
    await helper.async_update(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_TARGET: 80}
    )
    await helper.async_update(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_STATE: 1}
    )

    await _set_position(hass, helper.entity_id, 20)
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    helper.async_assert_service_values(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_TARGET: 80}
    )

    # Stopped; CurrentPosition still stale, so keep waiting.
    await helper.async_update(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_STATE: 2}
    )
    helper.async_assert_service_values(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_TARGET: 80}
    )

    await helper.async_update(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_CURRENT: 80}
    )
    helper.async_assert_service_values(
        ServicesTypes.WINDOW_COVERING, {CharacteristicsTypes.POSITION_TARGET: 20}
    )
    assert hass.states.get(helper.entity_id).state == "closing"
