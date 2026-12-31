"""Capture reversible targets before actions, then verify reproduced device states."""

from homeassistant.core import State
from homeassistant.helpers.state import async_reproduce_state

from .analyzer import as_list

# Only stateful, reproducible actions. Notifications, scripts, toggles, dynamic
# targets and scenes cannot be undone reliably and must never pretend otherwise.
VERBS = {
    "light": {"turn_on", "turn_off"},
    "switch": {"turn_on", "turn_off"},
    "input_boolean": {"turn_on", "turn_off"},
    "fan": {
        "turn_on",
        "turn_off",
        "set_percentage",
        "set_preset_mode",
        "oscillate",
        "set_direction",
    },
    "cover": {"open_cover", "close_cover", "set_cover_position", "set_cover_tilt_position"},
    "climate": {
        "turn_on",
        "turn_off",
        "set_temperature",
        "set_hvac_mode",
        "set_preset_mode",
        "set_fan_mode",
    },
    "lock": {"lock", "unlock"},
    "select": {"select_option"},
    "input_select": {"select_option"},
    "number": {"set_value"},
    "input_number": {"set_value"},
}
ATTRIBUTES = {
    "light": (
        "brightness",
        "color_mode",
        "color_temp_kelvin",
        "hs_color",
        "rgb_color",
        "rgbw_color",
        "rgbww_color",
        "xy_color",
        "effect",
    ),
    "fan": ("percentage", "preset_mode", "oscillating", "direction"),
    "cover": ("current_position", "current_tilt_position"),
    "climate": ("temperature", "target_temp_low", "target_temp_high", "preset_mode", "fan_mode"),
}


# Devices round a restored value to their own scale, so an exact comparison would
# report a successful restore as failed. Each allowance is one such rounding step.
TOLERANCE = {
    # 0-255 here, 0-254 steps or whole per cent on the device.
    "brightness": 3,
    # Hue and saturation in 254 steps: up to 0.71 degrees and 0.2 per cent.
    "hs_color": 2,
    # Derived from the same hue step.
    "rgb_color": 3,
    "rgbw_color": 3,
    "rgbww_color": 3,
}


def tolerance(key, value):
    if key == "color_temp_kelvin" and isinstance(value, (int, float)):
        # Colour temperature is set in whole mireds; one mired is this many kelvin.
        return value * value / 1_000_000 + 1
    return TOLERANCE.get(key, 0.1)


def targets(actions, resolve=lambda entity_id: entity_id):
    result = set()
    for action in actions:
        if "{{" in str(action) or "{%" in str(action):
            raise ValueError("rollback_unavailable")
        service = action.get("action", action.get("service", ""))
        if not service and "device_id" in action:
            kind = action.get("type")
            verb = {"open": "open_cover", "close": "close_cover"}.get(str(kind), kind)
            service = f"{action.get('domain')}.{verb}"
        target = action.get("target") or {}
        data = action.get("data") or {}
        # Hand-written YAML can hold text or nothing where a mapping belongs.
        if (
            not isinstance(service, str)
            or not isinstance(target, dict)
            or not isinstance(data, dict)
        ):
            raise ValueError("rollback_unavailable")
        domain, _, verb = service.partition(".")
        entities = as_list(target.get("entity_id", action.get("entity_id", data.get("entity_id"))))
        if (
            domain not in VERBS
            or verb not in VERBS[domain]
            or set(target) - {"entity_id"}
            or not entities
        ):
            raise ValueError("rollback_unavailable")
        for entity in entities:
            entity = resolve(entity)
            if (
                not isinstance(entity, str)
                or not entity.startswith(f"{domain}.")
                or entity.endswith(".all")
            ):
                raise ValueError("rollback_unavailable")
            result.add(entity)
    if not result:
        raise ValueError("rollback_unavailable")
    return result


def capture(hass, entity_ids):
    result = []
    for entity_id in sorted(entity_ids):
        state = hass.states.get(entity_id)
        if not state or state.state in {
            "unknown",
            "unavailable",
            "opening",
            "closing",
            "locking",
            "unlocking",
        }:
            return []
        attributes = {
            key: state.attributes[key]
            for key in ATTRIBUTES.get(state.domain, ())
            if key in state.attributes
        }
        # Off lights often retain an old color mode but no restorable color.
        if state.domain == "light" and state.state == "off":
            attributes = {}
        result.append({"entity_id": entity_id, "state": state.state, "attributes": attributes})
    return result


def matches(hass, states):
    if not states:
        return False
    for saved in states:
        current = hass.states.get(saved["entity_id"])
        if not current or current.state != saved["state"]:
            return False
        for key, value in saved["attributes"].items():
            actual = current.attributes.get(key)
            allowed = tolerance(key, value)
            if isinstance(value, (list, tuple)) and isinstance(actual, (list, tuple)):
                if len(value) != len(actual) or any(
                    abs(a - b) > allowed for a, b in zip(value, actual, strict=True)
                ):
                    return False
            elif (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and isinstance(actual, (int, float))
            ):
                if abs(actual - value) > allowed:
                    return False
            elif actual != value:
                return False
    return True


async def restore(hass, states, context):
    await async_reproduce_state(
        hass,
        [State(item["entity_id"], item["state"], item["attributes"]) for item in states],
        context=context,
    )
