"""Test the register catalog against its schema, invariants, translations and icons."""

import json
from pathlib import Path
import re
from typing import get_args

import probatio
import pytest
import yaml

from custom_components.systemair_save.catalog import (
    Alarm,
    Catalog,
    Detection,
    Kind,
    Platform,
    Register,
    async_load_catalog,
    load_catalog,
)
from custom_components.systemair_save.climate import FAN_AUTO, PRESETS
from custom_components.systemair_save.const import (
    DOMAIN,
    EXCHANGERS,
    EXTRA_CONTROLLERS,
    FEATURES,
    PARITIES,
    TRANSPORTS,
)
from custom_components.systemair_save.entity import MANUAL_LEVELS
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.number.const import (
    DEVICE_CLASS_UNITS as NUMBER_UNITS,
    NumberDeviceClass,
)
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS as SENSOR_UNITS,
    STATE_CLASS_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import icon, translation
from homeassistant.loader import async_get_integration

# Intentional shared register pairs in registers.yaml.
_ALLOWED_SHARED_REGISTERS = {
    frozenset({"clock_offset", "set_clock"}),
    frozenset({"filter_period", "filter_replaced_confirm"}),
    frozenset({"memory_writes", "memory_wear"}),
}


def test_catalog_filters_by_unit() -> None:
    """Keep only the hardware the unit has."""
    catalog = load_catalog()
    rotary = catalog.for_unit("rotary", [])
    counterflow = catalog.for_unit("counterflow", [*FEATURES, *EXTRA_CONTROLLERS])
    assert "moisture_transfer" in rotary.entities
    assert "passive_house" in rotary.entities
    assert "passive_house" not in counterflow.entities
    assert "defrosting_mode" not in rotary.entities
    assert "heater_demand" not in rotary.entities
    assert "eco_mode" not in rotary.entities
    assert "eco_mode_active" not in rotary.entities
    assert "eco_offset" not in rotary.entities
    assert "defrosting" in rotary.alarms
    assert "rotor_guard" not in counterflow.alarms
    assert {
        "defrosting_mode",
        "heater_demand",
        "eco_mode",
    } <= counterflow.entities.keys()
    assert counterflow.entities.keys() | rotary.entities.keys() == (
        catalog.entities.keys()
    )
    change_over = catalog.for_unit("rotary", ["change_over"])
    assert "frost_protection_temperature" in change_over.entities
    assert {"frost_protection", "frost_protection_sensor"} <= change_over.alarms.keys()


@pytest.mark.parametrize("mode", EXTRA_CONTROLLERS)
def test_extra_controller_modes(mode: str) -> None:
    """Add the extra controller's sensor, output and alarms in any mode."""
    catalog = load_catalog().for_unit("rotary", [mode])
    shared = {
        "extra_controller_temperature",
        "extra_controller_output",
        "extra_controller_circulation_pump",
        "extra_controller_actuator",
    }
    alarms = {"extra_controller", "extra_controller_sensor"}
    geo = {
        "geo_exchanger_mode",
        "geo_cooler_setpoint",
        "geo_cooler_activation",
        "geo_heater_setpoint",
        "geo_heater_activation",
    }
    preheater = {"preheater_high_outdoor_cutoff"}
    installed = mode != "none"
    assert shared & catalog.entities.keys() == (shared if installed else set())
    assert alarms & catalog.alarms.keys() == (alarms if installed else set())
    assert geo & catalog.entities.keys() == (geo if mode == "geo_exchanger" else set())
    assert preheater & catalog.entities.keys() == (
        preheater if mode == "preheater" else set()
    )


def test_extra_controller_mode_numbers() -> None:
    """Number the setup form's modes as the unit's mode register does."""
    options = load_catalog().entities["extra_controller_mode"].options
    assert options == dict(enumerate(EXTRA_CONTROLLERS))


def test_catalog_names_known_features() -> None:
    """Only require installed options that the setup form offers."""
    catalog = load_catalog()
    known = {*FEATURES, *EXTRA_CONTROLLERS[1:]}
    items: tuple[Register | Alarm, ...] = (
        *catalog.entities.values(),
        *catalog.alarms.values(),
    )
    for item in items:
        features = (item.feature,) if isinstance(item.feature, str) else item.feature
        assert set(features or ()) <= known, item.key
    assert catalog.detect.keys() <= set(FEATURES)


@pytest.mark.asyncio
async def test_async_load_catalog_cold_and_warm(hass: HomeAssistant) -> None:
    """Offload initial YAML parsing to the executor and reuse the cache thereafter."""
    load_catalog.cache_clear()
    cold = await async_load_catalog(hass)
    warm = await async_load_catalog(hass)
    assert cold is warm
    assert "user_mode" in cold.entities


def test_signed_32bit_field() -> None:
    """Encode signed 2-word registers with int32 instead of uint32."""
    reg = Register(key="signed32", register=100, input=True, words=2, signed=True)
    field, space = reg.fields()["signed32"]
    assert space == "input"
    assert field.decode([0xFFFF, 0xFFFF]) == -1


def test_free_cooling_and_signed_temperature_limits() -> None:
    """Verify catalog corrections against the Systemair service manuals."""
    entities = load_catalog().entities
    assert entities["free_cooling_outdoor_high_limit"].register == 4103
    assert entities["free_cooling_outdoor_high_limit"].step == 0.1
    assert entities["free_cooling_outdoor_low_limit"].register == 4104

    geo_sp = entities["geo_heater_setpoint"]
    assert (geo_sp.signed, geo_sp.min, geo_sp.max, geo_sp.step) == (True, -30, 10, 0.1)
    geo_act = entities["geo_heater_activation"]
    assert (geo_act.signed, geo_act.min, geo_act.max) == (True, -30, 0)
    assert entities["preheater_activation"].signed is True
    winter = entities["outdoor_compensation_winter_start"]
    assert (winter.signed, winter.min, winter.max) == (True, -40, 15)

    assert entities["eco_offset"].device_class == "temperature_delta"
    assert entities["cooling_recovery_limit"].device_class == "temperature_delta"
    assert entities["supply_temperature_p_band"].device_class == "temperature_delta"
    assert entities["moisture_transfer_p_band"].device_class is None
    assert entities["started"].device_class == "uptime"
    assert entities["set_clock"].volatile is True
    assert entities["set_clock"].occasional is False


def test_catalog_schema_and_invariants() -> None:
    """Validate every bundled registers.yaml row against schema and invariants."""
    register_schema = probatio.DataclassSchema(
        Register,
        additional_constraints={
            "platform": probatio.In(get_args(Platform.__value__)),
            "kind": probatio.In(get_args(Kind.__value__)),
        },
    )
    alarm_schema = probatio.DataclassSchema(Alarm)
    detection_schema = probatio.DataclassSchema(Detection)
    raw_path = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / DOMAIN
        / "registers.yaml"
    )
    document = yaml.safe_load(raw_path.read_text(encoding="utf-8"))
    for key, row in document["entities"].items():
        platform = row.get("platform") or (
            "sensor"
            if row.get("input")
            else "select"
            if row.get("options")
            else "number"
        )
        register_schema(
            {
                **({"idle": []} if "idle" not in row else {}),
                **row,
                "key": key,
                "platform": platform,
            }
        )
    for key, row in document["alarms"].items():
        alarm_schema({"key": key, **row})
    for row in document["detect"].values():
        detection_schema(row)

    catalog = load_catalog()
    entities = catalog.entities
    for key, item in entities.items():
        assert "." not in key, key
        fields = item.fields()
        assert item.field_keys() == tuple(fields), key
        if item.kind in ("supply_efficiency", "exhaust_efficiency"):
            assert item.register is None, key
            assert not fields, key
        else:
            assert item.register is not None and item.register >= 1, key
        assert item.minute is None or item.minute >= 1, key
        if (
            item.platform in ("number", "select", "switch", "time", "button")
            or item.volatile
            or item.occasional
        ):
            assert not item.input, key
        if not item.input and item.register is not None:
            assert item.words == 1 and item.kind != "timestamp", key
        if item.occasional:
            assert item.platform == "button", key
        if item.since is not None:
            assert item.kind == "rewrite", key
            assert entities[item.since].kind == "timestamp", key
        has_bounds = item.min is not None and item.max is not None
        if item.kind == "rewrite":
            assert has_bounds and item.ranges is None, key
        if item.platform == "number":
            assert (has_bounds and item.ranges is None) or (
                item.min is None and item.max is None and item.ranges is not None
            ), key
        if item.ranges is not None:
            assert item.unit_key is not None, key
            assert all(
                len(limits) == 2 and limits[0] < limits[1]
                for limits in item.ranges.values()
            ), key
        if item.min is not None and item.max is not None:
            assert item.min < item.max, key
        lows = [
            *([] if item.min is None else [item.min]),
            *(limits[0] for limits in (item.ranges or {}).values()),
        ]
        if any(low < 0 for low in lows):
            assert item.signed, key
        if item.platform == "select" and item.kind != "filter_kit":
            assert item.options is not None, key
        if item.kind == "filter_kit":
            assert item.platform == "select" and not item.options, key
        if item.kind == "time":
            assert item.minute is not None, key
        if item.kind == "alarm_type":
            assert key[-1] in ("a", "b", "c"), key
        assert (item.unit_key is None) == (item.units is None), key
        if item.unit_key is not None:
            assert item.unit_key in entities, key
        assert all(idle_key in entities for idle_key in item.idle), key


def test_catalog_register_spans_and_references() -> None:
    """Verify no unintended overlapping register spans and all references stay intact."""
    catalog = load_catalog()
    owners_by_addr: dict[tuple[str, int], set[str]] = {}
    for key, item in catalog.entities.items():
        for field, space in item.fields().values():
            for address in range(field.address, field.address + field.count):
                owners_by_addr.setdefault((space, address), set()).add(key)

    for slot, keys in owners_by_addr.items():
        if len(keys) > 1:
            assert frozenset(keys) in _ALLOWED_SHARED_REGISTERS, (slot, keys)

    for exchanger in EXCHANGERS:
        for feature_set in ([], [*FEATURES, *EXTRA_CONTROLLERS]):
            filtered = catalog.for_unit(exchanger, feature_set)
            for key, item in filtered.entities.items():
                if item.unit_key is not None:
                    assert item.unit_key in filtered.entities, (key, item.unit_key)
                if item.since is not None:
                    assert item.since in filtered.entities, (key, item.since)


@pytest.mark.asyncio
async def test_every_entity_is_named_and_drawn(hass: HomeAssistant) -> None:
    """Validate translations, placeholders, icons and HA classes/units for every entity."""
    await async_get_integration(hass, DOMAIN)
    strings = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    icons = (await icon.async_get_icons(hass, "entity", {DOMAIN}))[DOMAIN]
    raw_translations = json.loads(
        (
            Path(__file__).resolve().parent.parent
            / "custom_components"
            / DOMAIN
            / "translations"
            / "en.json"
        ).read_text(encoding="utf-8")
    )
    catalog: Catalog = load_catalog()
    used: dict[str, set[str]] = {"climate": {"unit"}, "fan": {"ventilation"}}
    expected_states: dict[tuple[str, str], set[str]] = {}
    for item in catalog.entities.values():
        if item.platform == "none":
            continue
        used.setdefault(item.platform, set()).add(item.translation_key)
        prefix = f"component.{DOMAIN}.entity.{item.platform}.{item.translation_key}"
        name = strings.get(f"{prefix}.name")
        assert name, item.key
        assert set(re.findall(r"\{(\w+)\}", name)) == set(item.placeholders), item.key
        if item.options:
            expected_states.setdefault(
                (item.platform, item.translation_key), set()
            ).update(item.options.values())
            assert len(set(item.options.values())) == len(item.options), item.key
            for option in item.options.values():
                assert strings.get(f"{prefix}.state.{option}"), (item.key, option)
        assert icons[item.platform][item.translation_key]["default"], item.key

        units = list(item.units.values()) if item.units else [item.unit]
        if item.platform == "sensor":
            if item.device_class:
                dc = SensorDeviceClass(item.device_class)
                valid = SENSOR_UNITS.get(dc)
                assert valid is None or all(u in valid for u in units), item.key
                if item.suggested_unit is not None and valid is not None:
                    assert item.suggested_unit in valid, item.key
                if item.state_class:
                    allowed_sc = DEVICE_CLASS_STATE_CLASSES.get(dc)
                    assert (
                        allowed_sc is None
                        or SensorStateClass(item.state_class) in allowed_sc
                    ), item.key
            if item.state_class:
                valid = STATE_CLASS_UNITS.get(SensorStateClass(item.state_class))
                assert valid is None or all(u in valid for u in units), item.key
        elif item.platform == "number" and item.device_class:
            valid = NUMBER_UNITS.get(NumberDeviceClass(item.device_class))
            assert valid is None or all(u in valid for u in units), item.key
        elif item.platform == "binary_sensor" and item.device_class:
            BinarySensorDeviceClass(item.device_class)
    expected_states[("sensor", "alarms")] = {"none", *catalog.alarms, "other"}
    expected_states[("fan", "ventilation")] = {"on", "off"}
    for platform, platform_icons in icons.items():
        assert set(platform_icons) == used[platform], platform
        for key, icon_entry in platform_icons.items():
            if "state" in icon_entry:
                assert set(icon_entry["state"]) <= expected_states.get(
                    (platform, key), set()
                ), (platform, key)
    # Validate climate state_attributes icons against actual fan_modes and preset_modes.
    climate_attrs = icons["climate"]["unit"]["state_attributes"]
    assert set(climate_attrs["fan_mode"]["state"]) == {FAN_AUTO, *MANUAL_LEVELS}
    assert set(climate_attrs["preset_mode"]["state"]) == set(PRESETS)

    for platform, platform_strings in raw_translations["entity"].items():
        assert set(platform_strings) == used[platform], platform
        for key, entity_strings in platform_strings.items():
            if "state" in entity_strings:
                assert set(entity_strings["state"]) == expected_states.get(
                    (platform, key), set()
                ), (platform, key)
    prefix = f"component.{DOMAIN}.entity.sensor.alarms"
    for alarm in ("none", *catalog.alarms, "other"):
        assert strings.get(f"{prefix}.state.{alarm}"), alarm

    # Validate config/options/selector/exceptions translation keys against constants.
    assert set(raw_translations["config"]["step"]["user"]["menu_options"]) == set(
        TRANSPORTS
    )
    assert set(raw_translations["config"]["error"]) == {
        "cannot_connect",
        "device_in_use",
    }
    assert set(raw_translations["config"]["abort"]) == {
        "already_configured",
        "entry_removed",
        "unique_id_mismatch",
        "unload_failed",
    }
    assert set(raw_translations["options"]["step"]["init"]["data"]) == {
        "installer",
        "allow_writes",
    }
    selectors = raw_translations["selector"]
    assert set(selectors["exchanger"]["options"]) == set(EXCHANGERS)
    assert set(selectors["extra_controller"]["options"]) == set(EXTRA_CONTROLLERS)
    assert set(selectors["features"]["options"]) == set(FEATURES)
    assert set(selectors["parity"]["options"]) == set(PARITIES)
    assert set(raw_translations["exceptions"]) == {
        "update_failed",
        "write_failed",
        "writes_disabled",
        "rewrite_out_of_range",
        "rewrite_too_soon",
        "fan_stop_not_allowed",
        "device_in_use",
    }
