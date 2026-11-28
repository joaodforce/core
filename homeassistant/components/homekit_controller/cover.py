"""Support for Homekit covers."""

from datetime import datetime
import logging
from typing import Any, override

from aiohomekit.model.characteristics import CharacteristicsTypes
from aiohomekit.model.services import Service, ServicesTypes
from propcache.api import cached_property

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
    CoverServiceArgument,
    CoverState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .connection import HKDevice
from .const import KNOWN_DEVICES
from .entity import HomeKitEntity

STATE_STOPPED = "stopped"

CURRENT_GARAGE_STATE_MAP = {
    0: CoverState.OPEN,
    1: CoverState.CLOSED,
    2: CoverState.OPENING,
    3: CoverState.CLOSING,
    4: STATE_STOPPED,
}

TARGET_GARAGE_STATE_MAP = {
    CoverState.OPEN: 0,
    CoverState.CLOSED: 1,
    STATE_STOPPED: 2,
}

CURRENT_WINDOW_STATE_MAP = {
    0: CoverState.CLOSING,
    1: CoverState.OPENING,
    2: STATE_STOPPED,
}

# Some accessories (e.g. the Aqara Hub E1) report PositionState as stopped
# after a new target is set but before the motor starts, and again before
# CurrentPosition is updated at the end of a move. Keep reporting the direction
# of travel in those gaps, for at most this many seconds.
PENDING_MOVE_START_TIMEOUT = 10
PENDING_MOVE_SETTLE_TIMEOUT = 3

# LOCAL (not upstream): command coordination for Aqara accessories (Hub E1),
# which ignore new targets while the motor runs; the Home app streams a target
# every ~250 ms while its slider is dragged. Position commands are held until
# none has arrived for COMMAND_HOLD_DEBOUNCE seconds (slider released) and the
# cover is idle. A command arriving mid-move first stops the motor through the
# same physical device's Matter cover, if there is one. COMMAND_HOLD_MAX caps
# how long a command waits for the cover to become idle.
COMMAND_HOLD_MANUFACTURERS = {"Aqara"}
COMMAND_HOLD_DEBOUNCE = 0.6
COMMAND_HOLD_MAX = 20

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Homekit covers."""
    hkid: str = config_entry.data["AccessoryPairingID"]
    conn: HKDevice = hass.data[KNOWN_DEVICES][hkid]

    @callback
    def async_add_service(service: Service) -> bool:
        if not (entity_class := ENTITY_TYPES.get(service.type)):
            return False
        info = {"aid": service.accessory.aid, "iid": service.iid}
        entity: HomeKitEntity = entity_class(conn, info)
        conn.async_migrate_unique_id(
            entity.old_unique_id, entity.unique_id, Platform.COVER
        )
        async_add_entities([entity])
        return True

    conn.add_listener(async_add_service)


class HomeKitGarageDoorCover(HomeKitEntity, CoverEntity):
    """Representation of a HomeKit Garage Door."""

    _attr_device_class = CoverDeviceClass.GARAGE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    @override
    def get_characteristic_types(self) -> list[str]:
        """Define the homekit characteristics the entity cares about."""
        return [
            CharacteristicsTypes.DOOR_STATE_CURRENT,
            CharacteristicsTypes.DOOR_STATE_TARGET,
            CharacteristicsTypes.OBSTRUCTION_DETECTED,
        ]

    @property
    def _state(self) -> str:
        """Return the current state of the garage door."""
        value = self.service.value(CharacteristicsTypes.DOOR_STATE_CURRENT)
        return CURRENT_GARAGE_STATE_MAP[value]

    @property
    @override
    def is_closed(self) -> bool:
        """Return true if cover is closed, else False."""
        return self._state == CoverState.CLOSED

    @property
    @override
    def is_closing(self) -> bool:
        """Return if the cover is closing or not."""
        return self._state == CoverState.CLOSING

    @property
    @override
    def is_opening(self) -> bool:
        """Return if the cover is opening or not."""
        return self._state == CoverState.OPENING

    @override
    async def async_open_cover(self, **kwargs: Any) -> None:
        """Send open command."""
        await self.set_door_state(CoverState.OPEN)

    @override
    async def async_close_cover(self, **kwargs: Any) -> None:
        """Send close command."""
        await self.set_door_state(CoverState.CLOSED)

    async def set_door_state(self, state: str) -> None:
        """Send state command."""
        await self.async_put_characteristics(
            {CharacteristicsTypes.DOOR_STATE_TARGET: TARGET_GARAGE_STATE_MAP[state]}
        )

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the optional state attributes."""
        obstruction_detected = self.service.value(
            CharacteristicsTypes.OBSTRUCTION_DETECTED
        )
        return {"obstruction-detected": obstruction_detected is True}


class HomeKitWindowCover(HomeKitEntity, CoverEntity):
    """Representation of a HomeKit Window or Window Covering."""

    _pending_move: CoverState | None = None
    _pending_from_position: int | None = None
    _cancel_pending_move: CALLBACK_TYPE | None = None
    _last_position_state: str | None = None
    _last_target_position: int | None = None
    _move_start_position: int | None = None
    _held_position: int | None = None
    _held_direction_shown: CoverState | None = None
    _sent_position: int | None = None
    _held_released: bool = True
    _cancel_hold_debounce: CALLBACK_TYPE | None = None
    _cancel_hold_max: CALLBACK_TYPE | None = None
    _stop_sent: bool = False

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Cancel the pending move timer."""
        self._async_clear_pending_move()
        for cancel in (self._cancel_hold_debounce, self._cancel_hold_max):
            if cancel is not None:
                cancel()
        await super().async_will_remove_from_hass()

    @callback
    @override
    def _async_write_ha_state(self) -> None:
        """Track pending moves before writing the state."""
        if self._sent_position is not None and self._sent_position == (
            self.service.value(CharacteristicsTypes.POSITION_TARGET)
        ):
            self._sent_position = None
        self._async_update_pending_move()
        super()._async_write_ha_state()
        self._async_maybe_send_held()

    @override
    async def async_put_characteristics(self, characteristics: dict[str, Any]) -> None:
        """Hold position commands for Aqara accessories (see COMMAND_HOLD_*)."""
        if self._command_hold_enabled and set(characteristics) == {
            CharacteristicsTypes.POSITION_TARGET
        }:
            await self._async_hold_position(
                characteristics[CharacteristicsTypes.POSITION_TARGET]
            )
            return
        await super().async_put_characteristics(characteristics)

    @property
    def _command_hold_enabled(self) -> bool:
        """Return True for accessories that need command coordination."""
        return (
            self.accessory_info.value(CharacteristicsTypes.MANUFACTURER)
            in COMMAND_HOLD_MANUFACTURERS
        )

    def _hardware_moving(self) -> bool:
        """Return True while the motor runs or the position has not settled."""
        state = CURRENT_WINDOW_STATE_MAP.get(
            self.service.value(CharacteristicsTypes.POSITION_STATE)
        )
        return (
            state in (CoverState.OPENING, CoverState.CLOSING)
            or self._pending_move is not None
            or self._sent_position is not None
        )

    def _direction_to(self, position: int | None) -> CoverState | None:
        """Return the direction from the current position to position."""
        current = self.service.value(CharacteristicsTypes.POSITION_CURRENT)
        if position is None or current is None or position == current:
            return None
        return CoverState.OPENING if position > current else CoverState.CLOSING

    def _local_direction(self) -> CoverState | None:
        """Return the direction of a sent or held command, if any."""
        if self._sent_position is not None:
            return self._direction_to(self._sent_position)
        if self._held_position is not None:
            # Frozen while dragging so it does not flip each time the finger
            # crosses the current position; recomputed on release.
            return self._held_direction_shown
        return None

    @callback
    def _async_hold_released(self, _now: datetime) -> None:
        """No new command for a while: the slider was released."""
        self._cancel_hold_debounce = None
        self._held_released = True
        self._held_direction_shown = self._direction_to(self._held_position)
        _LOGGER.debug(
            "%s: slider released at %s (moving=%s)",
            self.entity_id,
            self._held_position,
            self._hardware_moving(),
        )
        self._async_maybe_send_held()
        self.async_write_ha_state()

    @callback
    def _async_hold_expired(self, _now: datetime) -> None:
        """Send a held command even if the cover never reported idle."""
        self._cancel_hold_max = None
        _LOGGER.debug("%s: held command expired, sending anyway", self.entity_id)
        self._async_send_held()

    @callback
    def _async_maybe_send_held(self) -> None:
        """Send the held command once released and idle."""
        if (
            self._held_position is None
            or not self._held_released
            or self._hardware_moving()
        ):
            return
        self._async_send_held()

    @callback
    def _async_send_held(self) -> None:
        """Send the held command now."""
        if self._held_position is None:
            return
        position = self._held_position
        self._held_position = None
        self._held_direction_shown = None
        self._stop_sent = False
        _LOGGER.debug("%s: sending held target %s", self.entity_id, position)
        if self._cancel_hold_max is not None:
            self._cancel_hold_max()
            self._cancel_hold_max = None
        if position == self.service.value(CharacteristicsTypes.POSITION_CURRENT):
            self.async_write_ha_state()
            return
        # Report the move straight away, until the accessory echoes the target.
        self._sent_position = position
        self.hass.async_create_task(self._async_put_target(position), eager_start=True)

    async def _async_put_target(self, position: int) -> None:
        """Write the target; forget the sent position if the write fails."""
        try:
            await super().async_put_characteristics(
                {CharacteristicsTypes.POSITION_TARGET: position}
            )
        except Exception:
            self._sent_position = None
            self.async_write_ha_state()
            raise

    def _stop_twin_entity_id(self) -> str | None:
        """Return an available cover of the same physical device that can stop."""
        if self.registry_entry is None or self.registry_entry.device_id is None:
            return None
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get(self.registry_entry.device_id)
        serial = getattr(device, "serial_number", None)
        if not serial:
            return None
        for entry in er.async_get(self.hass).entities.values():
            if (
                entry.domain != "cover"
                or entry.platform == "homekit_controller"
                or entry.device_id is None
                or entry.disabled_by is not None
            ):
                continue
            other = dev_reg.async_get(entry.device_id)
            if getattr(other, "serial_number", None) != serial:
                continue
            state = self.hass.states.get(entry.entity_id)
            if (
                state is not None
                and state.state != "unavailable"
                and state.attributes.get("supported_features", 0)
                & CoverEntityFeature.STOP
            ):
                return entry.entity_id
        return None

    @callback
    def _async_update_pending_move(self) -> None:
        """Bridge the gaps where the accessory reports stopped mid-move."""
        position_state = CURRENT_WINDOW_STATE_MAP.get(
            self.service.value(CharacteristicsTypes.POSITION_STATE)
        )
        current = self.service.value(CharacteristicsTypes.POSITION_CURRENT)
        target = self.service.value(CharacteristicsTypes.POSITION_TARGET)
        last_state = self._last_position_state
        last_target = self._last_target_position
        self._last_position_state = position_state
        self._last_target_position = target

        if position_state in (CoverState.OPENING, CoverState.CLOSING):
            if last_state not in (CoverState.OPENING, CoverState.CLOSING):
                self._move_start_position = current
            self._async_clear_pending_move()
            return
        move_start_position = self._move_start_position
        self._move_start_position = None

        if position_state != STATE_STOPPED or current is None or target is None:
            self._async_clear_pending_move()
            return

        if self._pending_move is not None:
            if current != self._pending_from_position or current == target:
                self._async_clear_pending_move()
            return

        if target == current:
            return
        if last_state in (CoverState.OPENING, CoverState.CLOSING):
            if current != move_start_position:
                # CurrentPosition moved during travel, so it is not stale:
                # the cover really stopped short of its target.
                return
            direction = (
                CoverState.OPENING
                if last_state == CoverState.OPENING
                else CoverState.CLOSING
            )
            timeout = PENDING_MOVE_SETTLE_TIMEOUT
        elif last_target is not None and target != last_target:
            direction = CoverState.OPENING if target > current else CoverState.CLOSING
            timeout = PENDING_MOVE_START_TIMEOUT
        else:
            return

        self._pending_move = direction
        self._pending_from_position = current
        self._cancel_pending_move = async_call_later(
            self.hass, timeout, self._async_pending_move_expired
        )

    @callback
    def _async_pending_move_expired(self, _now: datetime) -> None:
        """Stop reporting a move the accessory never confirmed."""
        self._cancel_pending_move = None
        self._pending_move = None
        self._pending_from_position = None
        self.async_write_ha_state()

    @callback
    def _async_clear_pending_move(self) -> None:
        """Clear any pending move."""
        if self._cancel_pending_move is not None:
            self._cancel_pending_move()
            self._cancel_pending_move = None
        self._pending_move = None
        self._pending_from_position = None

    @callback
    @override
    def _async_reconfigure(self) -> None:
        """Reconfigure entity."""
        self._async_clear_property_cache(("supported_features",))
        super()._async_reconfigure()

    @override
    def get_characteristic_types(self) -> list[str]:
        """Define the homekit characteristics the entity cares about."""
        return [
            CharacteristicsTypes.POSITION_STATE,
            CharacteristicsTypes.POSITION_CURRENT,
            CharacteristicsTypes.POSITION_TARGET,
            CharacteristicsTypes.POSITION_HOLD,
            CharacteristicsTypes.VERTICAL_TILT_CURRENT,
            CharacteristicsTypes.VERTICAL_TILT_TARGET,
            CharacteristicsTypes.HORIZONTAL_TILT_CURRENT,
            CharacteristicsTypes.HORIZONTAL_TILT_TARGET,
            CharacteristicsTypes.OBSTRUCTION_DETECTED,
        ]

    @cached_property
    @override
    def supported_features(self) -> CoverEntityFeature:
        """Flag supported features."""
        features = (
            CoverEntityFeature.OPEN
            | CoverEntityFeature.CLOSE
            | CoverEntityFeature.SET_POSITION
        )

        if self.service.has(CharacteristicsTypes.POSITION_HOLD):
            features |= CoverEntityFeature.STOP

        if self.service.has(
            CharacteristicsTypes.VERTICAL_TILT_CURRENT
        ) or self.service.has(CharacteristicsTypes.HORIZONTAL_TILT_CURRENT):
            features |= (
                CoverEntityFeature.OPEN_TILT
                | CoverEntityFeature.CLOSE_TILT
                | CoverEntityFeature.SET_TILT_POSITION
            )

        return features

    @property
    @override
    def current_cover_position(self) -> int:
        """Return the current position of cover."""
        return self.service.value(CharacteristicsTypes.POSITION_CURRENT)

    @property
    @override
    def is_closed(self) -> bool:
        """Return true if cover is closed, else False."""
        return self.current_cover_position == 0

    @property
    @override
    def is_closing(self) -> bool:
        """Return if the cover is closing or not."""
        value = self.service.value(CharacteristicsTypes.POSITION_STATE)
        state = CURRENT_WINDOW_STATE_MAP[value]
        if state in (CoverState.OPENING, CoverState.CLOSING) or self._pending_move:
            return CoverState.CLOSING in (state, self._pending_move)
        return self._local_direction() == CoverState.CLOSING

    @property
    @override
    def is_opening(self) -> bool:
        """Return if the cover is opening or not."""
        value = self.service.value(CharacteristicsTypes.POSITION_STATE)
        state = CURRENT_WINDOW_STATE_MAP[value]
        if state in (CoverState.OPENING, CoverState.CLOSING) or self._pending_move:
            return CoverState.OPENING in (state, self._pending_move)
        return self._local_direction() == CoverState.OPENING

    @property
    def is_horizontal_tilt(self) -> bool:
        """Return True if the service has a horizontal tilt characteristic."""
        return (
            self.service.value(CharacteristicsTypes.HORIZONTAL_TILT_CURRENT) is not None
        )

    @property
    def is_vertical_tilt(self) -> bool:
        """Return True if the service has a vertical tilt characteristic."""
        return (
            self.service.value(CharacteristicsTypes.VERTICAL_TILT_CURRENT) is not None
        )

    @property
    @override
    def current_cover_tilt_position(self) -> int | None:
        """Return current position of cover tilt."""
        if self.is_vertical_tilt:
            char = self.service[CharacteristicsTypes.VERTICAL_TILT_CURRENT]
        elif self.is_horizontal_tilt:
            char = self.service[CharacteristicsTypes.HORIZONTAL_TILT_CURRENT]
        else:
            return None

        # Recalculate tilt_position. Convert arc to percent scale
        # based on min/max values.
        tilt_position = char.value
        min_value = char.minValue
        max_value = char.maxValue
        total_range = int(max_value or 0) - int(min_value or 0)

        if (
            tilt_position is None
            or min_value is None
            or max_value is None
            or total_range <= 0
        ):
            return None

        # inverted scale
        if min_value == -90 and max_value == 0:
            return abs(int(100 / total_range * (tilt_position - max_value)))
        # normal scale
        return abs(int(100 / total_range * (tilt_position - min_value)))

    @override
    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Send hold command."""
        await self.async_put_characteristics({CharacteristicsTypes.POSITION_HOLD: 1})

    @override
    async def async_open_cover(self, **kwargs: Any) -> None:
        """Send open command."""
        await self.async_set_cover_position(position=100)

    @override
    async def async_close_cover(self, **kwargs: Any) -> None:
        """Send close command."""
        await self.async_set_cover_position(position=0)

    @override
    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Send position command."""
        position = kwargs[CoverServiceArgument.POSITION]
        await self.async_put_characteristics(
            {CharacteristicsTypes.POSITION_TARGET: position}
        )

    async def _async_hold_position(self, position: int) -> None:
        """Hold a position command until released and idle."""
        if self._held_position is None:
            self._held_direction_shown = self._direction_to(position)
        self._held_position = position
        self._held_released = False
        _LOGGER.debug(
            "%s: holding target %s (moving=%s)",
            self.entity_id,
            position,
            self._hardware_moving(),
        )
        if self._cancel_hold_debounce is not None:
            self._cancel_hold_debounce()
        self._cancel_hold_debounce = async_call_later(
            self.hass, COMMAND_HOLD_DEBOUNCE, self._async_hold_released
        )
        if self._cancel_hold_max is None:
            self._cancel_hold_max = async_call_later(
                self.hass, COMMAND_HOLD_MAX, self._async_hold_expired
            )
        if self._hardware_moving() and not self._stop_sent:
            self._stop_sent = True
            twin = self._stop_twin_entity_id()
            _LOGGER.debug("%s: stopping mid-move via %s", self.entity_id, twin)
            if twin is not None:
                await self.hass.services.async_call(
                    "cover", "stop_cover", {"entity_id": twin}, blocking=False
                )
        self.async_write_ha_state()

    @override
    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Move the cover tilt to a specific position."""
        tilt_position = kwargs[CoverServiceArgument.TILT_POSITION]

        if self.is_vertical_tilt:
            char = self.service[CharacteristicsTypes.VERTICAL_TILT_TARGET]
        elif self.is_horizontal_tilt:
            char = self.service[CharacteristicsTypes.HORIZONTAL_TILT_TARGET]

        # Calculate tilt_position. Convert from 1-100 scale to arc
        # degree scale respecting possible min/max Values.
        min_value = char.minValue
        max_value = char.maxValue
        if min_value is None or max_value is None:
            raise ValueError(
                "Entity does not provide minValue and maxValue for the tilt"
            )

        # inverted scale
        if min_value == -90 and max_value == 0:
            tilt_position = int(
                tilt_position / 100 * (min_value - max_value) + max_value
            )
        else:
            tilt_position = int(
                tilt_position / 100 * (max_value - min_value) + min_value
            )

        await self.async_put_characteristics({char.type: tilt_position})

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the optional state attributes."""
        obstruction_detected = self.service.value(
            CharacteristicsTypes.OBSTRUCTION_DETECTED
        )
        if not obstruction_detected:
            return {}
        return {"obstruction-detected": obstruction_detected}


class HomeKitWindow(HomeKitWindowCover):
    """Representation of a HomeKit Window."""

    _attr_device_class = CoverDeviceClass.WINDOW


ENTITY_TYPES = {
    ServicesTypes.GARAGE_DOOR_OPENER: HomeKitGarageDoorCover,
    ServicesTypes.WINDOW_COVERING: HomeKitWindowCover,
    ServicesTypes.WINDOW: HomeKitWindow,
}
