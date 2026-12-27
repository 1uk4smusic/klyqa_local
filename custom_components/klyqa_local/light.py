"""Light platform for Klyqa Local."""

from __future__ import annotations

import asyncio
import logging
from math import ceil
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    EFFECT_OFF,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import KlyqaConfigEntry, KlyqaCoordinator
from .const import CONF_PRODUCT_ID, DOMAIN
from .effects import EFFECTS
from .protocol import KlyqaError

_LOGGER = logging.getLogger(__name__)

TRANSITION_MS = 500
# The longest fade the lamp accepts is not documented, so longer transitions are
# sent as a chain of short fades.
FADE_STEP_SECONDS = 5
MIN_KELVIN = 2000
MAX_KELVIN = 6500
ROUTINE_ID = 0
EFFECT_BY_SCENE_ID = {str(scene_id): name for name, (scene_id, _) in EFFECTS.items()}


def _between(start: Any, end: Any, part: float) -> Any:
    """Value (number or dict of numbers) at the given part of the way."""
    if start is None:
        return end
    if isinstance(end, dict):
        return {key: _between(start.get(key), value, part) for key, value in end.items()}
    return round(start + (end - start) * part)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KlyqaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([KlyqaLight(entry.runtime_data, entry)])


class KlyqaLight(CoordinatorEntity[KlyqaCoordinator], LightEntity):
    """A Klyqa light (bulb, strip or LED sign), RGB with optional white LEDs."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN
    _attr_supported_features = LightEntityFeature.EFFECT | LightEntityFeature.TRANSITION
    _attr_effect_list = [EFFECT_OFF, *EFFECTS]

    def __init__(self, coordinator: KlyqaCoordinator, entry: KlyqaConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = coordinator.unit_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.unit_id)},
            name=entry.data.get(CONF_NAME) or coordinator.unit_id,
            manufacturer="Klyqa / QConnex",
            model=entry.data.get(CONF_PRODUCT_ID),
            sw_version=(coordinator.data or {}).get("fwversion"),
        )
        # e.g. "@klyqa.lighting.rgb-cw-ww.e27"; the LED signs are RGB only
        self._has_white = "cw-ww" in (entry.data.get(CONF_PRODUCT_ID) or "")
        self._attr_supported_color_modes = (
            {ColorMode.COLOR_TEMP, ColorMode.RGB} if self._has_white else {ColorMode.RGB}
        )
        self._last_static: dict[str, Any] = {}
        self._fade: asyncio.Task[None] | None = None
        self._fade_target: dict[str, Any] = {}
        self._remember_static_color()

    @property
    def _data(self) -> dict[str, Any]:
        # during a fade show the target, not the steps, so that automations comparing
        # the state with what they asked for do not see a manual change
        return {**(self.coordinator.data or {}), **self._fade_target}

    def _remember_static_color(self) -> None:
        mode = self._data.get("mode")
        if mode == "rgb" and self.rgb_color:
            self._last_static = {ATTR_RGB_COLOR: self.rgb_color}
        elif self.color_mode == ColorMode.COLOR_TEMP and self.color_temp_kelvin:
            self._last_static = {ATTR_COLOR_TEMP_KELVIN: self.color_temp_kelvin}

    def _handle_coordinator_update(self) -> None:
        self._remember_static_color()
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool | None:
        status = self._data.get("status")
        return None if status is None else status == "on"

    @property
    def brightness(self) -> int | None:
        pct = self._data.get("brightness", {}).get("percentage")
        return None if pct is None else round(pct * 255 / 100)

    @property
    def color_mode(self) -> ColorMode:
        if self._has_white and self._data.get("mode") == "cct":
            return ColorMode.COLOR_TEMP
        return ColorMode.RGB

    @property
    def color_temp_kelvin(self) -> int | None:
        kelvin = self._data.get("temperature")
        return int(kelvin) if kelvin else None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        col = self._data.get("color")
        if not col:
            return None
        return (int(col["red"]), int(col["green"]), int(col["blue"]))

    @property
    def effect(self) -> str | None:
        data = self.coordinator.data or {}
        if data.get("mode") != "cmd":
            return EFFECT_OFF
        return EFFECT_BY_SCENE_ID.get(str(data.get("active_scene")), EFFECT_OFF)

    async def _start_effect(self, name: str) -> None:
        scene_id, commands = EFFECTS[name]
        if len(commands.split(";")) > 2:
            commands += "l 0;"  # loop multi-step scenes like the Klyqa app does
        await self._send(
            {
                "type": "routine",
                "action": "put",
                "id": ROUTINE_ID,
                "scene": str(scene_id),
                "commands": commands,
            }
        )
        await self._send({"type": "routine", "action": "start", "id": ROUTINE_ID})
        await self.coordinator.async_request_refresh()

    async def _send(self, message: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self.coordinator.async_send(message)
        except KlyqaError as err:
            raise HomeAssistantError(f"Klyqa: {err}") from err

    async def async_will_remove_from_hass(self) -> None:
        self._stop_fade()
        await super().async_will_remove_from_hass()

    def _stop_fade(self) -> None:
        self._fade_target = {}
        if self._fade:
            self._fade.cancel()
            self._fade = None

    async def _start_fade(self, target: dict[str, Any], seconds: float) -> None:
        """Fade to the target; returns after the first step, a new command ends the fade."""
        data = dict(self.coordinator.data or {})
        if "status" in target:
            # start dark instead of at the brightness the lamp had before it went off
            target.setdefault("brightness", data.get("brightness") or {"percentage": 100})
            data = {**data, **target, "brightness": {"percentage": 1}}
            await self._send({"type": "request", **{key: data[key] for key in target}, "transitionTime": 0})
            target.pop("status")
        elif "color" in target and data.get("mode") != "rgb":
            data.pop("color", None)
        elif "temperature" in target and data.get("mode") != "cct":
            data.pop("temperature", None)
        steps = max(1, ceil(seconds / FADE_STEP_SECONDS))
        step_seconds = seconds / steps
        messages = [
            {key: _between(data.get(key), value, step / steps) for key, value in target.items()}
            for step in range(1, steps + 1)
        ]
        fade = {"type": "request", "transitionTime": round(step_seconds * 1000)}
        if steps > 1:
            self._fade_target = target
        try:
            await self._send({**fade, **messages[0]})
        except HomeAssistantError:
            self._fade_target = {}
            raise
        if steps > 1 and self._fade_target is target:  # no newer command meanwhile
            self._fade = self.hass.async_create_background_task(
                self._continue_fade(fade, messages, step_seconds), f"{self.entity_id} fade"
            )

    async def _continue_fade(
        self, fade: dict[str, Any], messages: list[dict[str, Any]], step_seconds: float
    ) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        sent = messages[0]
        try:
            for step, values in enumerate(messages[1:], 1):
                await asyncio.sleep(start + step * step_seconds - loop.time())
                if not self.is_on:  # switched off elsewhere, e.g. in the Klyqa app
                    return
                if values == sent:
                    continue
                try:
                    await self.coordinator.async_send({**fade, **values})
                except KlyqaError as err:
                    _LOGGER.debug("Fade step of %s failed: %s", self.entity_id, err)
                else:
                    sent = values
            if sent != messages[-1]:
                await self._send({**fade, **messages[-1]})
        finally:
            if self._fade is asyncio.current_task():  # not replaced by a new command
                self._fade = None
                self._fade_target = {}
                self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        values: dict[str, Any] = {} if self.is_on else {"status": "on"}
        effect = kwargs.get(ATTR_EFFECT)
        if effect in EFFECTS:
            self._stop_fade()
            if values:
                await self._send({"type": "request", **values})
                values = {}
            await self._start_effect(effect)
        elif (
            effect == EFFECT_OFF
            and ATTR_RGB_COLOR not in kwargs
            and ATTR_COLOR_TEMP_KELVIN not in kwargs
        ):
            # a static colour ends the running routine
            kwargs |= self._last_static or {ATTR_RGB_COLOR: self.rgb_color or (255, 255, 255)}
        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs[ATTR_RGB_COLOR]
            values["color"] = {"red": red, "green": green, "blue": blue}
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            values["temperature"] = min(
                MAX_KELVIN, max(MIN_KELVIN, kwargs[ATTR_COLOR_TEMP_KELVIN])
            )
        if ATTR_BRIGHTNESS in kwargs:
            values["brightness"] = {
                "percentage": max(1, round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
            }
        if not values:
            return
        self._stop_fade()
        seconds = kwargs.get(ATTR_TRANSITION) or 0
        if seconds and effect not in EFFECTS:
            await self._start_fade(values, seconds)
            return
        # Everything in one message, without a fade when switching on: otherwise the
        # lamp first shows the brightness and colour it had before it went off.
        fade = {"transitionTime": 0 if "status" in values else TRANSITION_MS}
        answer = await self._send({"type": "request", **values, **fade})
        for key, value in values.items():
            if answer.get(key) != value:  # not taken over: send it on its own
                await self._send({"type": "request", key: value, **fade})

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._stop_fade()
        await self._send({"type": "request", "status": "off"})
