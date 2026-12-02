"""Tests for the native-automation plumbing: HA's own live apply path, the
pure whitelist validator, and the PHIL9000 registry store.

The writer test is the proof that creating native automations needs no HA
restart: create/update/delete go through HA's own machinery — automation
config validated with HA's validator, atomic write into automations.yaml,
then the targeted `automation.reload {id}` service call (the same post-write
hook HA's own automation editor runs). The component entity appears, updates
and disappears live within the running HA.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.setup import async_setup_component

from custom_components.phil9000.automation_validate import (
    NativeValidation,
    build_allowed_entities,
    demo_equivalence_errors,
    report_tolerates_placeholder,
    validate_native_automation,
)
from custom_components.phil9000.automation_writer import (
    AutomationBuildError,
    async_delete_automation,
    async_get_item,
    async_lookup_entity_id,
    async_set_automation,
    automation_state,
)
from custom_components.phil9000.models import NativeAutomationRecord
from custom_components.phil9000.yaml_store import NativeAutomationStore

pytest.importorskip("pytest_homeassistant_custom_component")

OFFICE = "binary_sensor.office_presence"
_ALLOWED = {OFFICE, "light.kitchen", "media_player.front_room_appletv"}


def _item(alias: str = "Writer test") -> dict:
    return {
        "id": "rec-writetest01",
        "alias": alias,
        "mode": "single",
        "triggers": [{"platform": "state", "entity_id": "light.kitchen", "to": "on"}],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
    }


def _service_exists(domain: str, service: str) -> bool:
    return (domain, service) in {
        ("light", "turn_on"),
        ("light", "turn_off"),
        ("media_player", "media_pause"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    }


# -- the writer's live apply path ------------------------------------------------


@pytest.fixture
async def live_automation_hass(hass, tmp_path):  # noqa: ANN001
    """A running HA with an isolated config dir and the automation component.

    The reload path reads configuration.yaml as well as automations.yaml, so
    the fixture provides both in the test's own config dir.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    # Standard HA layout: the automation domain IS automations.yaml via the
    # include — the targeted reload re-reads this mapping.
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    (config_dir / "automations.yaml").write_text("[]")
    hass.config.config_dir = str(config_dir)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    return hass


async def test_writer_creates_updates_and_deletes_live(live_automation_hass) -> None:  # noqa: F821
    hass = live_automation_hass
    """Create → the automation entity exists in the RUNNING HA; update and
    delete apply live too. No restart, no config-entry dance."""
    item = _item()
    assert await async_set_automation(hass, item) == item["id"]

    entity_id = async_lookup_entity_id(hass, item["id"])
    assert entity_id and entity_id.startswith("automation.")
    state = hass.states.get(entity_id)
    assert state is not None and state.state == "on"  # enabled
    assert state.attributes["friendly_name"] == "Writer test"

    # Update in place: the stored config changes under the same id.
    updated = _item(alias="Writer test v2")
    await async_set_automation(hass, updated)
    stored = await async_get_item(hass, item["id"])
    assert stored is not None and stored["alias"] == "Writer test v2"

    # The live state follows HA's own last_triggered/enable attributes.
    live = automation_state(hass, item["id"])
    assert live["in_ha"] is True and live["missing"] is False
    assert live["enabled"] is True and live["entity_id"] == entity_id
    assert live["last_fired"] is None  # never fired yet

    # Delete: the item leaves automations.yaml and the entity disappears.
    assert await async_delete_automation(hass, item["id"])
    assert await async_get_item(hass, item["id"]) is None
    assert (await async_delete_automation(hass, item["id"])) is False  # idempotent
    # The removed entity leaves a restored snapshot in the state machine —
    # HA's standard behaviour for deleted registry entities.
    state = hass.states.get(entity_id)
    assert state is None or state.state == "unavailable"


async def test_concurrent_creates_cannot_lose_items(  # noqa: F821
    live_automation_hass, monkeypatch
) -> None:
    """Review #5 F6: create/delete read automations.yaml, edit the list and
    write it back. Two writers running concurrently interleaved — whoever
    READ last could WRITE first, silently dropping the other's automation.
    The file read-modify-write is now serialised per Home Assistant."""
    import threading

    from custom_components.phil9000 import automation_writer

    hass = live_automation_hass
    gate = threading.Event()
    writes: list[list[str]] = []
    real_write = automation_writer._write_items

    def watched_write(path, items):  # noqa: ANN001, ANN202
        writes.append([str(i.get("id")) for i in items])
        if len(writes) == 1:
            gate.wait(5)  # the first writer stalls between read and write
        real_write(path, items)

    monkeypatch.setattr(automation_writer, "_write_items", watched_write)

    first, second = _item(alias="Race one"), _item(alias="Race two")
    first["id"], second["id"] = "rec-race-one", "rec-race-two"
    # release the stalled writer once it is mid-write
    releaser = asyncio.create_task(_release_gate_when(writes, gate))
    ids = await asyncio.gather(
        asyncio.create_task(async_set_automation(hass, first)),
        asyncio.create_task(async_set_automation(hass, second)),
    )
    await releaser
    assert ids == ["rec-race-one", "rec-race-two"]
    # Without the writer lock the stalled first write lands LAST, from a
    # pre-second-create snapshot — "rec-race-two" silently vanishes.
    assert await async_get_item(hass, "rec-race-one") is not None
    assert await async_get_item(hass, "rec-race-two") is not None


async def _release_gate_when(writes: list[list[str]], gate: Any) -> None:
    for _ in range(200):
        if len(writes) >= 1:
            gate.set()
            return
        await asyncio.sleep(0.02)
    gate.set()


async def test_writer_refuses_configs_ha_rejects(live_automation_hass) -> None:  # noqa: F821
    hass = live_automation_hass
    """HA's own validator runs first: nothing is written when HA would fail."""
    broken = _item()
    broken["triggers"] = [{"platform": "not_a_platform", "entity_id": "light.kitchen"}]
    with pytest.raises(Exception):  # noqa: B017,PT011 — vol.Invalid
        await async_set_automation(hass, broken)
    assert await async_get_item(hass, broken["id"]) is None  # nothing written


async def test_writer_rolls_back_when_the_entity_fails(live_automation_hass, monkeypatch) -> None:  # noqa: F821
    """The post-apply gate: when HA fails to build the entity (late-failing
    templates and the like surface only at build time), the writer rolls the
    item back out of automations.yaml and raises — the stored file must
    never hold a dead PHIL9000 entry."""
    from custom_components.phil9000 import automation_writer

    hass = live_automation_hass
    monkeypatch.setattr(automation_writer, "async_lookup_entity_id", lambda h, item_id: None)
    with pytest.raises(AutomationBuildError):
        await async_set_automation(hass, _item())
    assert await async_get_item(hass, "rec-writetest01") is None  # rolled out of the file


async def test_reader_skips_malformed_entries(live_automation_hass) -> None:  # noqa: F821
    """F9 regression: one hand-edited scalar entry in automations.yaml must not
    crash every read/create path — it is skipped, valid items still resolve."""
    from custom_components.phil9000 import automation_writer

    hass = live_automation_hass
    automation_writer._automations_path(hass).write_text(
        "- just a string\n- id: good_item\n  alias: Good\n"
    )
    assert await async_get_item(hass, "good_item") == {"id": "good_item", "alias": "Good"}
    assert await async_get_item(hass, "missing") is None


async def test_writer_rolls_back_when_reload_raises(
    live_automation_hass,
    monkeypatch,  # noqa: F821
) -> None:
    """F9 regression: if automation.reload raises after the item is written,
    the item is rolled out of automations.yaml (never a dead entry)."""
    from custom_components.phil9000 import automation_writer

    hass = live_automation_hass

    async def boom(h: Any, item_id: str) -> None:
        raise RuntimeError("reload exploded")

    monkeypatch.setattr(automation_writer, "_async_reload", boom)
    with pytest.raises(AutomationBuildError):
        await async_set_automation(hass, _item())
    # The bad item must not linger in the file (read it directly — reload is mocked).
    items = automation_writer._read_items(automation_writer._automations_path(hass))
    assert all(str(i.get("id")) != "rec-writetest01" for i in items)


# -- the pure whitelist validator ------------------------------------------------


def test_validator_refuses_bare_to_state_comparison() -> None:
    """Live 0.15.3 bug (prompt example's fault): `trigger.to_state == 'paused'`
    compares a State OBJECT to a string — always false, both choose branches
    dead, automation silently does nothing. Refuse it for the repair retry."""
    bare = validate_native_automation(
        {
            "triggers": [{"trigger": "state", "entity_id": OFFICE, "to": "on"}],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": "{{ trigger.to_state == 'on' }}",
                            "sequence": [
                                {"action": "light.turn_on", "target": {"entity_id": "light.k"}}
                            ],
                        }
                    ]
                }
            ],
        },
        allowed_entities={OFFICE, "light.k"},
        service_exists=lambda d, s: (d, s) == ("light", "turn_on"),
    )
    assert not bare.ok
    assert any("trigger.to_state.state" in e for e in bare.errors)

    proper = validate_native_automation(
        {
            "triggers": [{"trigger": "state", "entity_id": OFFICE, "to": "on"}],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": "{{ trigger.to_state.state == 'on' }}",
                            "sequence": [
                                {"action": "light.turn_on", "target": {"entity_id": "light.k"}}
                            ],
                        }
                    ]
                }
            ],
        },
        allowed_entities={OFFICE, "light.k"},
        service_exists=lambda d, s: (d, s) == ("light", "turn_on"),
    )
    assert proper.ok


def test_validator_refuses_mixed_case_service_spelling() -> None:
    """Review #5 (hm): the service gate used the lowercase entity-id regex, so
    "Persistent_notification.Create" skipped the existence check entirely and
    fell through unjudged. HA's service names are lowercase: any domain.service
    shaped value with uppercase in it is refused outright."""
    result = validate_native_automation(
        {
            "triggers": [{"trigger": "state", "entity_id": OFFICE, "to": "on"}],
            "actions": [
                {
                    "service": "Persistent_notification.Create",
                    "data": {"message": "x"},
                }
            ],
        },
        allowed_entities={OFFICE},
        service_exists=lambda d, s: False,
    )
    assert not result.ok
    assert any("lower-case" in e for e in result.errors)


def test_validator_accepts_clean_choose_config() -> None:
    """The toggle-pair as a native choose — entities all demonstrated."""
    result = validate_native_automation(
        {
            "triggers": [
                {
                    "platform": "state",
                    "entity_id": "media_player.front_room_appletv",
                    "to": "paused",
                },
                {
                    "platform": "state",
                    "entity_id": "media_player.front_room_appletv",
                    "to": "playing",
                },
            ],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": [
                                {
                                    "condition": "state",
                                    "entity_id": "media_player.front_room_appletv",
                                    "state": "paused",
                                }
                            ],
                            "sequence": [
                                {
                                    "action": "light.turn_on",
                                    "target": {"entity_id": "light.kitchen"},
                                }
                            ],
                        },
                        {
                            "conditions": [
                                {
                                    "condition": "state",
                                    "entity_id": "media_player.front_room_appletv",
                                    "state": "playing",
                                }
                            ],
                            "sequence": [
                                {
                                    "action": "light.turn_off",
                                    "target": {"entity_id": "light.kitchen"},
                                }
                            ],
                        },
                    ]
                }
            ],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert result.ok
    assert result.config["mode"] == "queued"  # multi-trigger: safe default
    assert result.adjusted is True  # mode was absent
    assert result.warnings == []


def test_validator_upgrades_explicit_single_to_queued_for_multi_trigger() -> None:
    """Live v0.15.2: the model still writes 'mode: single' with two triggers
    despite the prompt rule; 'single' would silently drop a second firing
    while an action runs (rapid pause/play leaves the light wrong)."""
    result = validate_native_automation(
        {
            "triggers": [
                {"trigger": "state", "entity_id": OFFICE, "to": "on"},
                {"trigger": "state", "entity_id": OFFICE, "to": "off"},
            ],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
            "mode": "single",
        },
        allowed_entities={OFFICE, "light.kitchen"},
        service_exists=lambda d, s: (d, s) == ("light", "turn_on"),
    )
    assert result.ok
    assert result.config["mode"] == "queued"
    assert result.adjusted is True
    assert any("queued" in w for w in result.warnings)


def test_validator_keeps_explicit_restart_and_single_trigger_single() -> None:
    """'restart'/'parallel' are deliberate; a lone trigger stays 'single'."""
    restart = validate_native_automation(
        {
            "triggers": [
                {"trigger": "state", "entity_id": OFFICE, "to": "on"},
                {"trigger": "state", "entity_id": OFFICE, "to": "off"},
            ],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
            "mode": "restart",
        },
        allowed_entities={OFFICE, "light.kitchen"},
        service_exists=lambda d, s: (d, s) == ("light", "turn_on"),
    )
    assert restart.ok and restart.config["mode"] == "restart"
    lone = validate_native_automation(
        {
            "triggers": [{"trigger": "state", "entity_id": OFFICE, "to": "on"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
        },
        allowed_entities={OFFICE, "light.kitchen"},
        service_exists=lambda d, s: (d, s) == ("light", "turn_on"),
    )
    assert lone.ok and lone.config["mode"] == "single"


def test_build_allowed_entities_unions_observed_taught_and_config() -> None:
    """Review #8 F6: ONE rule, four origins. Observed ∪ taught sources ∪
    config entities; a generator source is consumed, an empty source adds
    nothing, and config=None contributes nothing."""
    config = {
        "triggers": [{"platform": "state", "entity_id": "binary_sensor.office_presence"}],
        "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}],
    }
    allowed = build_allowed_entities(
        ["light.kitchen"],
        (entity for entity in ["sensor.demo_once"]),
        ["binary_sensor.kitchen_presence"],
        (),
        config=config,
    )
    assert allowed == {
        "light.kitchen",
        "sensor.demo_once",
        "binary_sensor.kitchen_presence",
        "binary_sensor.office_presence",
        "switch.desk",
    }
    # config=None is the create gate's shape: the config being validated is
    # NEVER trusted into the whitelist (that would defeat the gate).
    assert build_allowed_entities(["a.b"], ["c.d"]) == {"a.b", "c.d"}


def test_validator_refuses_hallucinated_entities() -> None:
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.hallway_ghost"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert not result.ok
    assert any("light.hallway_ghost" in err for err in result.errors)


def test_validator_refuses_device_and_area_targeting() -> None:
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen"}],
            "actions": [{"action": "light.turn_on", "target": {"area_id": "kitchen"}}],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert not result.ok
    assert any("area_id" in err for err in result.errors)


def test_validator_accepts_device_trigger_but_not_device_id_targeting() -> None:
    """The exemption is scoped to the trigger node, where device_id is how the
    integration addresses the device — never to an action target."""
    result = validate_native_automation(
        {
            "triggers": [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": "e2a5c33f07fb6ac88ad5ac18dae67520",
                    "type": "action",
                    "subtype": "on",
                    "id": "d1",
                }
            ],
            "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}],
        },
        allowed_entities=_ALLOWED | {"switch.desk"},
        service_exists=_service_exists,
    )
    assert result.ok, result.errors

    targeted = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen", "to": "on"}],
            "actions": [
                {
                    "action": "switch.turn_on",
                    "target": {"device_id": "e2a5c33f07fb6ac88ad5ac18dae67520"},
                }
            ],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert not targeted.ok
    assert any("device_id" in err for err in targeted.errors)


def test_validator_refuses_device_trigger_without_device_or_type() -> None:
    """A device trigger missing the addressing an integration needs cannot
    reach any device — refuse it as an invented shape."""
    for trigger in (
        {"platform": "device", "type": "action", "subtype": "on"},
        {"platform": "device", "device_id": "abc123", "subtype": "on"},
    ):
        result = validate_native_automation(
            {
                "triggers": [trigger],
                "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}],
            },
            allowed_entities=_ALLOWED | {"switch.desk"},
            service_exists=_service_exists,
        )
        assert not result.ok
        assert any("device_id" in err and "type" in err for err in result.errors)


def test_validator_checks_service_existence() -> None:
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen"}],
            "actions": [
                {"action": "light.blink_like_2026", "target": {"entity_id": "light.kitchen"}}
            ],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert not result.ok
    assert any("light.blink_like_2026" in err for err in result.errors)


def test_placeholder_tolerance_is_a_token_match_not_a_substring() -> None:
    """Only a report whose every error is the placeholder service being absent
    is forgiven. An unrelated refusal that merely mentions the service name
    must NOT be silently tolerated (the substring bug)."""
    missing = NativeValidation(
        errors=[
            ".actions[0]: service persistent_notification.create does not exist in Home Assistant"
        ]
    )
    assert report_tolerates_placeholder(missing)

    # Same words, different problem — a template reference, not a missing service.
    unrelated = NativeValidation(
        errors=[".actions[0]: template references persistent_notification.create, never observed"]
    )
    assert not report_tolerates_placeholder(unrelated)

    # A real refusal alongside the placeholder still fails: the pattern is broken.
    mixed = NativeValidation(
        errors=[
            ".actions[0]: service persistent_notification.create does not exist in Home Assistant",
            ".triggers[0]: light.ghost was never demonstrated or observed — refusing it",
        ]
    )
    assert not report_tolerates_placeholder(mixed)

    # No errors at all → nothing to tolerate.
    assert not report_tolerates_placeholder(NativeValidation())


def test_template_entity_id_is_refused() -> None:
    """F10 regression: a template-valued entity_id names its target only when
    Home Assistant renders it, so the whitelist can never check it. It used to
    be skipped silently — now it is refused, keeping "only demonstrated or
    observed entities" a promise rather than a hope."""
    config = {
        "triggers": [{"platform": "state", "entity_id": "{{ trigger.entity_id }}"}],
        "actions": [{"action": "light.turn_on", "entity_id": "light.kitchen"}],
    }
    report = validate_native_automation(
        config, allowed_entities=_ALLOWED, service_exists=_service_exists
    )
    assert not report.ok
    assert any("not a literal entity id" in e for e in report.errors)


def test_template_inside_an_entity_id_list_is_refused() -> None:
    """One template among literal ids does not smuggle through the list."""
    config = {
        "triggers": [
            {
                "platform": "state",
                "entity_id": [OFFICE, "{{ states('input_text.target_now') }}"],
            }
        ],
        "actions": [{"action": "light.turn_on", "entity_id": "light.kitchen"}],
    }
    report = validate_native_automation(
        config, allowed_entities=_ALLOWED, service_exists=_service_exists
    )
    assert not report.ok
    assert any("not a literal entity id" in e for e in report.errors)
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen"}],
            "actions": [
                {
                    "action": "light.turn_on",
                    "target": {"entity_id": "light.kitchen"},
                    "data": {"brightness": "{{ states('light.hallway_ghost') | int }}"},
                }
            ],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert not result.ok
    assert any("light.hallway_ghost" in err for err in result.errors)


def test_validator_converts_integer_weekdays() -> None:
    """HA's time conditions want mon..sun strings; models hand ISO ints."""
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen"}],
            "conditions": [{"condition": "time", "after": "19:00:00", "weekday": [1, 5, 6]}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert result.ok and result.adjusted
    assert result.config["conditions"][0]["weekday"] == ["mon", "fri", "sat"]
    assert any("Home Assistant needs mon..sun" in warning for warning in result.warnings)


def test_validator_refuses_double_quoted_template_entity() -> None:
    """F5 regression: the whitelist scan must catch double-quoted ``states("…")``
    (common LLM output), not just single quotes — else a hallucinated entity
    slips past the check entirely."""
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen"}],
            "actions": [
                {
                    "action": "light.turn_on",
                    "target": {"entity_id": "light.kitchen"},
                    "data": {"brightness_pct": '{{ states("light.secret") == "on" and 60 or 10 }}'},
                }
            ],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert not result.ok
    assert any("light.secret" in err for err in result.errors)


def test_validator_leaves_weekday_payload_outside_time_nodes() -> None:
    """F7 regression: a ``weekday`` int in a service-call payload (not a time
    trigger/condition) is a legitimate value — never rewritten to a day name."""
    result = validate_native_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "light.kitchen"}],
            "actions": [
                {"action": "test.schedule", "data": {"weekday": 3, "hour": 7}},
            ],
        },
        allowed_entities=_ALLOWED,
        service_exists=lambda domain, service: True,
    )
    assert result.config["actions"][0]["data"]["weekday"] == 3
    assert not any("mon..sun" in warning for warning in result.warnings)


def test_validator_drops_duplicate_trigger_platform_keys() -> None:
    """HA refuses a trigger carrying both 'trigger' and 'platform'; the live
    Apple TV proposal had both — the duplicate goes, with a warning."""
    result = validate_native_automation(
        {
            "triggers": [
                {
                    "trigger": "state",
                    "platform": "state",
                    "entity_id": "light.kitchen",
                    "to": "on",
                }
            ],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    assert result.ok and result.adjusted
    trigger = result.config["triggers"][0]
    assert "trigger" not in trigger and trigger["platform"] == "state"
    assert any("only one" in warning for warning in result.warnings)


def test_validator_leaves_conflicting_trigger_keys_for_ha() -> None:
    """Equal values are a duplicate; conflicting ones are not ours to guess."""
    result = validate_native_automation(
        {
            "triggers": [{"trigger": "state", "platform": "numeric", "entity_id": "light.kitchen"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
        },
        allowed_entities=_ALLOWED,
        service_exists=_service_exists,
    )
    trigger = result.config["triggers"][0]
    assert trigger["trigger"] == "state" and trigger["platform"] == "numeric"


# -- the registry store ----------------------------------------------------------


def test_native_automation_store_roundtrip(tmp_path) -> None:  # noqa: ANN001
    store = NativeAutomationStore(tmp_path / "native.yaml")
    assert store.load() == []
    record = NativeAutomationRecord(
        id="rec-store01",
        name="Light sync",
        description="Light follows the TV",
        demo={"triggers": [{"entity_id": "light.kitchen"}]},
        created_at="2026-11-29T10:00:00+00:00",
        hits=3,
    )
    store.save([record])
    loaded = store.load()
    assert loaded[0].name == "Light sync"
    assert loaded[0].demo["triggers"][0]["entity_id"] == "light.kitchen"
    assert loaded[0].hits == 3
    loaded[0].description = "v2"
    assert store.load()[0].description == "Light follows the TV"  # detached copies
    record.description = "v2"
    store.save([record])
    assert store.load()[0].description == "v2"
    # NOTE: no upsert/remove convenience on purpose — the runtime mutates in
    # memory and saves under the native lock; disk-based read-modify-write
    # helpers would bypass it (lost-update race), so they were removed.


# -- event-entity trigger shapes (2026-12-01 live incident) -------------------


_BUTTON = "event.beehive_button_action"
_OCCUPIED = "input_boolean.beehive_occupied"


def _press_services(domain: str, service: str) -> bool:
    return _service_exists(domain, service) or (
        domain == "input_boolean" and service in {"turn_on", "turn_off"}
    )


def test_validator_refuses_bus_event_triggers() -> None:
    """`platform: event` addressed by an entity's slug can never fire.

    The live LLM pass turned an event.* press demo into
    `platform: event / event_type: beehive_button_action`: HA event entities
    report on the generic `event` bus event, not under an entity-named one.
    PHIL9000 never compiles bus-event triggers, so the gate refuses them.
    """
    config = {
        "triggers": [
            {
                "platform": "event",
                "event_type": "beehive_button_action",
                "event_data": {"action": True},
            }
        ],
        "actions": [{"action": "input_boolean.turn_on", "target": {"entity_id": _OCCUPIED}}],
    }
    report = validate_native_automation(
        config,
        allowed_entities=_ALLOWED | {_BUTTON, _OCCUPIED},
        service_exists=_press_services,
    )
    assert not report.ok
    assert any("platform event" in error for error in report.errors)


def test_validator_refuses_to_on_event_entity_state_trigger() -> None:
    """An event entity's state is the fire timestamp: `to: on` is dead."""
    config = {
        "triggers": [{"platform": "state", "entity_id": _BUTTON, "to": "on"}],
        "actions": [{"action": "input_boolean.turn_on", "target": {"entity_id": _OCCUPIED}}],
    }
    report = validate_native_automation(
        config,
        allowed_entities=_ALLOWED | {_BUTTON, _OCCUPIED},
        service_exists=_press_services,
    )
    assert not report.ok
    assert any("timestamp" in error for error in report.errors)


def test_validator_accepts_the_canonical_press_shape() -> None:
    """Bare state trigger on the button + event_type attribute branch passes."""
    config = {
        "triggers": [{"platform": "state", "entity_id": _BUTTON, "id": "t1"}],
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [
                            {
                                "condition": "template",
                                "value_template": (
                                    "{{ trigger.to_state is not none and"
                                    " trigger.to_state.attributes.event_type == 'on' }}"
                                ),
                            }
                        ],
                        "sequence": [
                            {"action": "input_boolean.turn_on", "target": {"entity_id": _OCCUPIED}}
                        ],
                    }
                ]
            }
        ],
        "mode": "single",
    }
    report = validate_native_automation(
        config,
        allowed_entities=_ALLOWED | {_BUTTON, _OCCUPIED},
        service_exists=_press_services,
    )
    assert report.ok, report.errors


# -- demo equivalence: the demonstration is the contract ---------------------


def test_equivalence_requires_every_recorded_trigger_and_action() -> None:
    """A draft that drops a demonstrated trigger or action is refused."""
    errors = demo_equivalence_errors(
        {
            "triggers": [{"platform": "state", "entity_id": OFFICE, "to": "on"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.k"}}],
        },
        trigger_entities={OFFICE, "binary_sensor.kitchen"},
        action_calls={("light.turn_on", "light.k"), ("switch.turn_on", "switch.desk")},
    )
    assert any("binary_sensor.kitchen was recorded as a trigger" in e for e in errors)
    assert any("switch.turn_on" in e and "switch.desk" in e for e in errors)


def test_equivalence_refuses_triggers_and_actions_nobody_demonstrated() -> None:
    """What was not demonstrated may not appear: record it first."""
    errors = demo_equivalence_errors(
        {
            "triggers": [
                {"platform": "state", "entity_id": OFFICE, "to": "on"},
                {"platform": "state", "entity_id": "binary_sensor.kitchen"},
            ],
            "actions": [
                {"action": "light.turn_on", "target": {"entity_id": "light.k"}},
                {"action": "switch.turn_off", "target": {"entity_id": "switch.garage"}},
            ],
        },
        trigger_entities={OFFICE},
        action_calls={("light.turn_on", "light.k")},
    )
    assert any("binary_sensor.kitchen was never demonstrated" in e for e in errors)
    assert any("switch.turn_off" in e and "switch.garage" in e for e in errors)


def test_equivalence_accepts_choose_branches_and_merged_presses() -> None:
    """The faithful shapes pass: legacy `trigger:` key, entity lists, and
    demonstrated actions living inside choose branches."""
    config = {
        "triggers": [
            {"trigger": "state", "entity_id": ["event.button", "media_player.tv"], "to": "paused"}
        ],
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [],
                        "sequence": [
                            {
                                "action": "input_boolean.turn_on",
                                "target": {"entity_id": "input_boolean.x"},
                            }
                        ],
                    },
                    {
                        "conditions": [],
                        "sequence": [
                            {
                                "action": "input_boolean.turn_off",
                                "target": {"entity_id": "input_boolean.x"},
                            }
                        ],
                    },
                ]
            }
        ],
    }
    errors = demo_equivalence_errors(
        config,
        trigger_entities={"event.button", "media_player.tv"},
        action_calls={
            ("input_boolean.turn_on", "input_boolean.x"),
            ("input_boolean.turn_off", "input_boolean.x"),
        },
    )
    assert errors == []


def test_equivalence_tolerates_the_placeholder_service() -> None:
    """The zero-action candidate's placeholder is not an invented action."""
    errors = demo_equivalence_errors(
        {
            "triggers": [{"platform": "state", "entity_id": OFFICE}],
            "actions": [
                {
                    "action": "persistent_notification.create",
                    "target": {"entity_id": OFFICE},
                }
            ],
        },
        trigger_entities={OFFICE},
        action_calls=set(),
    )
    assert errors == []
