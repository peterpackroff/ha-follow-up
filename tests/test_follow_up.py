"""Run against real Home Assistant in local Docker; no hardware is touched."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.follow_up import async_remove_entry, ws_get, ws_propose, ws_save, ws_status
from custom_components.follow_up.analyzer import (
    fingerprint,
    infer_checks,
    needs_trigger,
    seconds,
    suggest,
)
from custom_components.follow_up.config_flow import settings_schema
from custom_components.follow_up.const import DEFAULTS, DOMAIN, MAX_CHECKPOINTS, RETRY_DELAYS
from custom_components.follow_up.rollback import matches, targets
from custom_components.follow_up.runtime import FollowUpManager, validate_settings
from homeassistant import bootstrap, loader
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.script import DATA_SCRIPTS
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util


class AnalyzerTests(unittest.TestCase):
    def test_multi_target_recovery_does_not_overwrite_later_outcome(self):
        step = suggest(
            {
                "actions": [
                    {"action": "light.turn_on", "target": {"entity_id": ["light.a", "light.b"]}},
                    {"action": "light.turn_off", "target": {"entity_id": "light.a"}},
                ]
            },
            DEFAULTS,
        )["checkpoints"][0]
        self.assertEqual(
            {a["target"]["entity_id"]: a["action"] for a in step["actions"]},
            {"light.a": "light.turn_off", "light.b": "light.turn_on"},
        )

    def test_net_outcomes_keep_last_action_per_entity(self):
        plan = suggest(
            {
                "actions": [
                    {"action": "light.turn_on", "target": {"entity_id": "light.hall"}},
                    {"action": "switch.turn_on", "target": {"entity_id": "switch.porch"}},
                    {"action": "light.turn_off", "target": {"entity_id": "light.hall"}},
                ]
            },
            DEFAULTS,
        )
        step = plan["checkpoints"][0]
        self.assertEqual(
            {check["entity_id"]: check["state"] for check in step["checks"]},
            {"light.hall": "off", "switch.porch": "on"},
        )
        self.assertNotIn("light.turn_on", [action["action"] for action in step["actions"]])
        self.assertEqual(len(step["rollback_actions"]), 3)

    def test_api_denies_non_administrators(self):
        connection = SimpleNamespace(user=SimpleNamespace(is_admin=False))
        for handler in (ws_get, ws_status, ws_propose, ws_save):
            with self.assertRaises(Unauthorized):
                handler(SimpleNamespace(), connection, {"id": 1})

    def test_pir_wait_and_cooldown(self):
        plan = suggest(
            {
                "actions": [
                    {"action": "light.turn_on", "target": {"entity_id": "light.hall"}},
                    {
                        "wait_for_trigger": [
                            {
                                "trigger": "state",
                                "entity_id": "binary_sensor.pir",
                                "to": "off",
                                "for": {"seconds": 90},
                            }
                        ]
                    },
                    {"delay": "00:00:30"},
                    {"action": "light.turn_off", "target": {"entity_id": "light.hall"}},
                ]
            },
            DEFAULTS,
        )
        step = plan["checkpoints"][0]
        self.assertTrue(step["enabled"])
        self.assertEqual(step["actions"][0]["action"], "light.turn_off")
        self.assertEqual(step["checks"][0]["state"], "off")
        self.assertEqual(step["guards"][0]["conditions"][0]["for"], {"seconds": 90})
        self.assertEqual(step["guard_delay"], 30)

    def test_branch_guards_are_mutually_exclusive(self):
        plan = suggest(
            {
                "actions": [
                    {
                        "if": [
                            {"condition": "state", "entity_id": "binary_sensor.pir", "state": "off"}
                        ],
                        "then": [
                            {"action": "light.turn_off", "target": {"entity_id": "light.hall"}}
                        ],
                        "else": [
                            {"action": "light.turn_on", "target": {"entity_id": "light.hall"}}
                        ],
                    }
                ]
            },
            DEFAULTS,
        )
        self.assertEqual(len(plan["checkpoints"]), 2)
        self.assertEqual(plan["checkpoints"][1]["guards"][0]["condition"], "not")

    def test_ambiguous_path_never_autoenables(self):
        for action in [
            {"action": "light.toggle", "target": {"entity_id": "light.hall"}},
            {"action": "light.turn_off", "target": {"area_id": "hall"}},
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.hall"},
                "data": {"brightness_pct": 50},
            },
            {"action": "notify.mobile_app_phone", "data": {"message": "Hello"}},
        ]:
            self.assertFalse(infer_checks(action))
            plan = suggest({"actions": [action]}, DEFAULTS)
            self.assertFalse(plan["checkpoints"][0]["enabled"])
        plan = suggest(
            {
                "actions": [
                    {"delay": "{{ unknown }}"},
                    {"action": "light.turn_off", "target": {"entity_id": "light.hall"}},
                ]
            },
            DEFAULTS,
        )
        self.assertFalse(plan["checkpoints"][0]["enabled"])

    def test_unlock_open_and_disarm_are_never_enabled_automatically(self):
        for action in [
            {"action": "lock.unlock", "target": {"entity_id": "lock.front_door"}},
            {"action": "cover.open_cover", "target": {"entity_id": "cover.gate"}},
            {
                "device_id": "abc",
                "domain": "lock",
                "type": "unlock",
                "entity_id": "lock.front_door",
            },
            {
                "action": "alarm_control_panel.alarm_disarm",
                "target": {"entity_id": "alarm_control_panel.home"},
            },
        ]:
            step = suggest({"actions": [action]}, DEFAULTS)["checkpoints"][0]
            self.assertFalse(step["enabled"], action)
            self.assertIn("owner_must_enable", step["warnings"])
        # One sensitive target is enough to leave the whole follow-up to the owner.
        step = suggest(
            {
                "actions": [
                    {"action": "light.turn_on", "target": {"entity_id": "light.hall"}},
                    {"action": "lock.unlock", "target": {"entity_id": "lock.front_door"}},
                    {"action": "light.turn_off", "target": {"entity_id": "light.porch"}},
                ]
            },
            DEFAULTS,
        )["checkpoints"][0]
        self.assertFalse(step["enabled"])
        self.assertEqual(len(step["checks"]), 3)
        for action in [
            {"action": "lock.lock", "target": {"entity_id": "lock.front_door"}},
            {"action": "cover.close_cover", "target": {"entity_id": "cover.gate"}},
        ]:
            step = suggest({"actions": [action]}, DEFAULTS)["checkpoints"][0]
            self.assertTrue(step["enabled"], action)
            self.assertEqual(step["warnings"], [])

    def test_nothing_after_a_stop_is_followed_up(self):
        plan = suggest(
            {
                "actions": [
                    {
                        "if": [
                            {"condition": "state", "entity_id": "binary_sensor.pir", "state": "on"}
                        ],
                        "then": [
                            {"action": "light.turn_on", "target": {"entity_id": "light.hall"}},
                            {"stop": "Somebody is there"},
                            {"action": "light.turn_on", "target": {"entity_id": "light.never"}},
                        ],
                    },
                    {"action": "light.turn_off", "target": {"entity_id": "light.hall"}},
                ]
            },
            DEFAULTS,
        )
        # Only the path which does not stop reaches the final light-off.
        self.assertEqual(len(plan["checkpoints"]), 1)
        step = plan["checkpoints"][0]
        self.assertTrue(step["enabled"])
        self.assertEqual(step["guards"][0]["condition"], "not")
        self.assertEqual(
            [a["target"]["entity_id"] for a in step["rollback_actions"]], ["light.hall"]
        )
        self.assertNotIn("light.never", json.dumps(plan))
        self.assertIn("stop_path", plan["warnings"])

    def test_odd_automation_data_gives_a_draft_not_an_error(self):
        for action in [
            {"action": "light.turn_off", "target": {"entity_id": "light.hall"}, "data": None},
            {"action": "light.turn_off", "target": None, "data": {"entity_id": "light.hall"}},
            {"action": "light.turn_off", "target": "light.hall"},
            {"action": "light.turn_off", "target": {"entity_id": "light.hall"}, "data": "text"},
            {"action": None, "target": {"entity_id": "light.hall"}},
            {"device_id": "abc", "domain": "light", "type": ["turn_off"], "entity_id": "light.x"},
            {"choose": {"conditions": [], "sequence": []}},
            {"choose": ["text", None]},
            {"choose": None, "default": "text"},
            {"if": None, "then": None},
            {"sequence": None},
            "text",
        ]:
            plan = suggest({"actions": [action]}, DEFAULTS)
            for step in plan["checkpoints"]:
                self.assertIsInstance(step["enabled"], bool, action)
        self.assertEqual(suggest({"actions": None}, DEFAULTS)["checkpoints"], [])
        self.assertEqual(suggest({"actions": "text"}, DEFAULTS)["checkpoints"], [])
        for action in [
            {"action": "light.turn_off", "target": None},
            {"action": "light.turn_off", "data": "text"},
            {"action": None},
        ]:
            with self.assertRaisesRegex(ValueError, "rollback_unavailable"):
                targets([action])

    def test_every_suggestion_can_be_saved(self):
        def branches(count):
            return [
                {
                    "if": [
                        {"condition": "state", "entity_id": f"input_boolean.b{i}", "state": "on"}
                    ],
                    "then": [{"action": "light.turn_on", "target": {"entity_id": f"light.l{i}"}}],
                    "else": [{"action": "light.turn_off", "target": {"entity_id": f"light.l{i}"}}],
                }
                for i in range(count)
            ]

        self.assertEqual(MAX_CHECKPOINTS, 64)
        plan = suggest({"actions": branches(6)}, DEFAULTS)
        self.assertEqual(len(plan["checkpoints"]), MAX_CHECKPOINTS)
        with self.assertRaisesRegex(ValueError, "too_many_branches"):
            suggest({"actions": branches(7)}, DEFAULTS)

    def test_optional_notification_can_be_emptied_again(self):
        schema = settings_schema({**DEFAULTS, "notify_action": "notify.mobile_app_phone"})
        marker = next(key for key in schema.schema if str(key) == "notify_action")
        self.assertEqual(marker.description, {"suggested_value": "notify.mobile_app_phone"})
        # The form sends no value for an emptied text field.
        skipped = ("notify_action", "on_failure")
        submitted = schema({key: DEFAULTS[key] for key in DEFAULTS if key not in skipped})
        self.assertNotIn("notify_action", submitted)
        self.assertEqual(validate_settings(submitted)["notify_action"], "")

    def test_trigger_dependent_conditions_are_recognised(self):
        self.assertTrue(needs_trigger([{"condition": "trigger", "id": "evening"}]))
        self.assertTrue(needs_trigger(["{{ trigger.to_state.state == 'on' }}"]))
        self.assertTrue(
            needs_trigger(
                {
                    "condition": "or",
                    "conditions": [
                        {"condition": "template", "value_template": "{{ trigger.id == 'a' }}"}
                    ],
                }
            )
        )
        self.assertFalse(
            needs_trigger([{"condition": "state", "entity_id": "light.hall", "state": "off"}])
        )

    def test_duration_and_invalid_settings(self):
        self.assertEqual(seconds("02:00:00"), 7200)
        self.assertEqual(seconds({"minutes": 2}), 120)
        for value in [-1, float("nan"), "{{x}}", {"weeks": 3}]:
            with self.assertRaises((ValueError, TypeError)):
                seconds(value)
        for override in [
            {"interval": 0},
            {"attempts": 0},
            {"notify_action": "shell_command.any"},
            {"interval": float("inf")},
        ]:
            with self.assertRaises(ValueError):
                validate_settings(override)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_retrigger_cancels_inflight_restore_before_new_generation(self):
        await self.restore_mode()
        self.hass.states.async_set("switch.test_light", "off")
        await self.arm_due()
        old_run = self.run_state()
        self.hass.states.async_set("switch.test_light", "on")
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def blocking_restore(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch("custom_components.follow_up.rollback.restore", side_effect=blocking_restore):
            task = asyncio.create_task(self.manager.tick())
            await asyncio.wait_for(started.wait(), timeout=5)
            await self.manager.arm(self.entity_id)
            await asyncio.wait_for(task, timeout=5)
        self.assertTrue(stopped.is_set())
        self.assertEqual(old_run["status"], "cancelled")
        self.assertNotEqual(self.run_state()["id"], old_run["id"])
        self.assertEqual(self.run_state()["attempts"], 0)

    async def restore_mode(self):
        self.plan["on_failure"] = "restore"
        await self.manager.save_plan(self.entity_id, self.plan)

    async def test_restore_captures_before_action_and_verifies_devices(self):
        await self.restore_mode()
        self.hass.states.async_set("switch.test_light", "off")
        await self.arm_due()
        self.hass.states.async_set("switch.test_light", "on")
        await self.manager.tick()
        self.assertTrue(self.run_state()["restoring"])
        self.assertEqual(self.hass.states.get("switch.test_light").state, "off")
        await self.due_tick()
        self.assertEqual(self.run_state()["reason"], "rolled_back")

    async def test_no_historical_snapshot_no_restore(self):
        await self.restore_mode()
        await self.manager.arm(self.entity_id, started=time.time() - 10)
        await self.due_tick()
        self.assertEqual(self.run_state()["reason"], "rollback_snapshot_missing")
        self.assertEqual(len(self.calls), 0)

    async def test_restore_never_reports_success_without_feedback(self):
        await self.restore_mode()
        self.hass.states.async_set("switch.test_light", "off")
        await self.arm_due()
        self.hass.states.async_set("switch.test_light", "on")
        self.real_recovery = False
        for _ in range(6):
            await self.due_tick()
        self.assertEqual(self.run_state()["status"], "failed")
        self.assertEqual(self.run_state()["attempts"], 2)

    async def test_restore_rejects_irreversible_actions(self):
        from custom_components.follow_up.rollback import targets

        for action in [
            {"action": "notify.mobile_app_phone", "data": {"message": "test"}},
            {"action": "light.toggle", "target": {"entity_id": "light.hall"}},
            {"action": "light.turn_on", "target": {"area_id": "hall"}},
        ]:
            with self.assertRaisesRegex(ValueError, "rollback_unavailable"):
                targets([action])

    async def test_restore_snapshot_survives_reload(self):
        await self.restore_mode()
        await self.arm_due()
        old_snapshot = deepcopy(self.run_state()["before"])
        saved = await self.manager.store.async_load()
        self.assertEqual(next(iter(saved["runs"].values()))["before"], old_snapshot)
        await self.manager.arm(self.entity_id)
        self.assertEqual(self.run_state()["attempts"], 0)

    async def test_real_automation_event_captures_before_first_service(self):
        await self.restore_mode()
        await self.manager.start()
        self.hass.bus.async_fire("follow_up_test_trigger")
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get("switch.test_light").state, "off")
        self.assertEqual(self.run_state()["before"][0]["state"], "on")

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        self.hass.loop.set_debug(False)
        loader.async_setup(self.hass)
        self.hass.config.time_zone = "Europe/Copenhagen"
        self.calls = []
        self.real_recovery = True

        async def recovery(call):
            self.calls.append(call)
            if "switch.test_ring" in call.data.get("entity_id", []):
                # Changes on every call without ever reaching "off".
                self.hass.states.async_set(
                    "switch.test_ring", "on", {"calls": len(self.calls)}, context=call.context
                )
            elif self.real_recovery:
                self.hass.states.async_set("switch.test_light", "off", context=call.context)

        self.hass.states.async_set("switch.test_light", "on")
        self.hass.states.async_set("binary_sensor.test_pir", "off")
        self.hass.states.async_set("switch.test_ring", "on")
        config = {
            "persistent_notification": {},
            "automation": [
                {
                    "id": "follow_up_test",
                    "alias": "Test light",
                    "triggers": [{"trigger": "event", "event_type": "follow_up_test_trigger"}],
                    "actions": [
                        {"action": "switch.turn_off", "target": {"entity_id": "switch.test_light"}}
                    ],
                },
                {
                    "id": "follow_up_test_conditional",
                    "alias": "Test light only when on",
                    "triggers": [{"trigger": "event", "event_type": "follow_up_test_conditional"}],
                    "conditions": [
                        {"condition": "state", "entity_id": "switch.test_light", "state": "on"}
                    ],
                    "actions": [
                        {"action": "switch.turn_off", "target": {"entity_id": "switch.test_light"}}
                    ],
                },
                {
                    "id": "follow_up_test_ring",
                    "alias": "Test ring",
                    "triggers": [{"trigger": "state", "entity_id": "switch.test_ring"}],
                    "actions": [
                        {"action": "switch.turn_off", "target": {"entity_id": "switch.test_ring"}}
                    ],
                },
            ],
        }
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, self.hass))
        self.hass.services.async_register("switch", "turn_off", recovery)
        await self.hass.async_start()
        await self.hass.async_block_till_done()
        entities = {e.unique_id: e.entity_id for e in self.hass.data["automation"].entities}
        self.entity_id = entities["follow_up_test"]
        self.conditional_id = entities["follow_up_test_conditional"]
        self.ring_id = entities["follow_up_test_ring"]
        self.manager = FollowUpManager(
            self.hass,
            SimpleNamespace(
                options={
                    **DEFAULTS,
                    "interval": 5,
                    "attempts": 2,
                    "settle_seconds": 1,
                    "watch_triggers": False,
                }
            ),
        )
        self.plan = self.manager.proposal(self.entity_id)
        self.plan["enabled"] = True
        self.plan["notify"] = False
        self.plan["checkpoints"][0]["guards"] = [
            {"condition": "state", "entity_id": "binary_sensor.test_pir", "state": "off"}
        ]
        await self.manager.save_plan(self.entity_id, self.plan)

    async def asyncTearDown(self):
        await self.manager.close()
        await self.hass.async_stop()
        self.temp.cleanup()

    def run_state(self):
        return next(iter(self.manager.data["runs"].values()))

    async def arm_due(self):
        await self.manager.arm(self.entity_id)
        self.run_state()["next_check"] = 0

    async def due_tick(self):
        self.run_state()["next_check"] = 0
        await self.manager.tick()
        await self.hass.async_block_till_done()

    async def tick_after(self, seconds, manager=None, settle=True):
        """Tick as if this many seconds had passed (a wait, or HA being down)."""
        real = time.time
        with patch(
            "custom_components.follow_up.runtime.time.time", side_effect=lambda: real() + seconds
        ):
            await (manager or self.manager).tick()
            if settle:
                await self.hass.async_block_till_done()

    async def test_reached_result_is_final_when_conditions_stop_applying(self):
        # "Turn off if the light is on": the automation's own success makes its
        # condition false. The run must end there, not wait for the condition.
        self.plan["checkpoints"][0]["guards"] = [
            {"condition": "state", "entity_id": "switch.test_light", "state": "on"}
        ]
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.manager.arm(self.entity_id)
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.tick()
        await self.tick_after(2)
        self.assertEqual(self.run_state()["status"], "succeeded", self.run_state())
        # Hours later somebody switches the light on again.
        self.hass.states.async_set("switch.test_light", "on")
        await self.tick_after(6 * 3600)
        self.assertFalse(self.calls)

    async def test_result_seen_during_wait_is_not_undone_by_manual_change(self):
        self.plan["interval"] = 60
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.manager.arm(self.entity_id)
        self.assertGreater(self.run_state()["next_check"], time.time() + 30)
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.tick()
        # Device response time (1 s here) passed, still before the scheduled check.
        await self.tick_after(2)
        self.assertEqual(self.run_state()["status"], "succeeded", self.run_state())
        self.assertEqual(self.run_state()["reason"], "expected_state")
        # Somebody changes it back by hand; the action must not be repeated.
        self.hass.states.async_set("switch.test_light", "on")
        await self.tick_after(600)
        self.assertFalse(self.calls)

    async def test_brief_result_is_not_success_before_device_response_time(self):
        self.plan["interval"] = 60
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.manager.arm(self.entity_id)
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.tick()
        # An optimistic state that reverts at once is not a confirmed result.
        self.hass.states.async_set("switch.test_light", "on")
        await self.tick_after(2)
        self.assertEqual(self.run_state()["status"], "waiting")
        self.assertFalse(self.calls)
        await self.tick_after(61)
        self.assertEqual(len(self.calls), 1)

    async def test_result_already_present_before_action_is_due_is_not_success(self):
        # Light on -> wait for the PIR -> light off: "off" before the automation
        # has switched the light on says nothing about the final step.
        self.hass.states.async_set("switch.test_light", "off")
        self.hass.states.async_set("binary_sensor.test_pir", "on")
        await self.manager.arm(self.entity_id)
        await self.manager.tick()
        await self.tick_after(60)
        self.assertEqual(self.run_state()["status"], "waiting")
        self.hass.states.async_set("switch.test_light", "on")
        self.hass.states.async_set("binary_sensor.test_pir", "off")
        self.hass.states.async_set("switch.test_ring", "on")
        await self.tick_after(120)
        self.assertEqual(len(self.calls), 1)

    async def test_unchanged_result_counts_once_action_is_due(self):
        # Already as wanted when the automation ran (e.g. unlocking an unlocked
        # door): confirmed at once, so a later manual change is left alone.
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.arm(self.entity_id)
        await self.manager.tick()
        await self.tick_after(2)
        self.assertEqual(self.run_state()["status"], "succeeded", self.run_state())
        self.hass.states.async_set("switch.test_light", "on")
        await self.tick_after(600)
        self.assertFalse(self.calls)

    async def test_run_still_waiting_for_conditions_expires_without_acting(self):
        self.hass.states.async_set("binary_sensor.test_pir", "on")
        await self.manager.arm(self.entity_id)
        await self.manager.tick()
        await self.tick_after(23 * 3600)
        self.assertEqual(self.run_state()["status"], "waiting")
        # The conditions apply again, but only after the run has become too old.
        self.hass.states.async_set("binary_sensor.test_pir", "off")
        self.hass.states.async_set("switch.test_ring", "on")
        await self.tick_after(25 * 3600)
        await self.tick_after(25 * 3600 + 10)
        self.assertFalse(self.calls)
        self.assertEqual(self.run_state()["status"], "cancelled")
        self.assertEqual(self.run_state()["reason"], "expired")
        self.assertFalse(self.manager.data["incidents"])

    async def test_old_run_is_discarded_at_startup_after_long_downtime(self):
        await self.manager.arm(self.entity_id)
        await self.manager.tick()
        await self.manager.store.async_save(self.manager.data)
        restored = FollowUpManager(self.hass, self.manager.entry)
        await restored.start()
        try:
            run = next(iter(restored.data["runs"].values()))
            self.assertEqual(run["status"], "waiting")
            # Home Assistant comes back three days later; the result is still missing.
            await self.tick_after(3 * 86400, restored)
            await self.tick_after(3 * 86400 + 10, restored)
            self.assertFalse(self.calls)
            self.assertEqual(run["status"], "failed", run)
            self.assertEqual(run["reason"], "expired")
            self.assertEqual(restored.data["incidents"][-1]["reason"], "expired")
        finally:
            await restored.close()

    async def test_short_restart_keeps_pending_run_within_its_window(self):
        self.plan["interval"] = 60
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.manager.arm(self.entity_id)
        await self.manager.tick()
        await self.manager.store.async_save(self.manager.data)
        restored = FollowUpManager(self.hass, self.manager.entry)
        await restored.start()
        try:
            await self.tick_after(70, restored)
            self.assertEqual(len(self.calls), 1)
        finally:
            await restored.close()

    async def test_sent_recovery_is_still_verified_after_deadline(self):
        await self.arm_due()
        await self.manager.tick()
        self.assertEqual(self.run_state()["status"], "verifying")
        await self.tick_after(3 * 86400)
        self.assertEqual(self.run_state()["status"], "succeeded")
        self.assertEqual(len(self.calls), 1)

    async def test_own_action_making_condition_false_does_not_unregister_run(self):
        plan = self.manager.proposal(self.conditional_id)
        plan["enabled"] = True
        plan["notify"] = False
        plan["watch_triggers"] = True
        await self.manager.save_plan(self.conditional_id, plan)
        await self.manager.start()
        self.hass.bus.async_fire("follow_up_test_conditional")
        await self.hass.async_block_till_done()
        # The automation ran, so its "light is on" condition is no longer true
        # when the independent trigger listener evaluates it.
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.hass.states.get("switch.test_light").state, "off")
        run = self.manager.data["runs"][f"{self.conditional_id}/step-1"]
        self.assertNotEqual(run["status"], "cancelled", run)
        self.assertIn("trigger", run["variables"])
        # Its result was missing before the actions ran and is there now: confirmed,
        # although the automation's condition can no longer become true.
        await self.manager.tick()
        await self.tick_after(2)
        self.assertEqual(run["status"], "succeeded", run)

    async def test_slow_storage_does_not_split_one_trigger_into_two_runs(self):
        plan = self.manager.proposal(self.conditional_id)
        plan["enabled"] = True
        plan["notify"] = False
        plan["watch_triggers"] = True
        await self.manager.save_plan(self.conditional_id, plan)
        await self.manager.start()
        save = self.manager.store.async_save

        async def slow_save(data):
            # Longer than the window in which both reports of one trigger belong together.
            await asyncio.sleep(0.8)
            await save(data)

        with patch.object(self.manager.store, "async_save", side_effect=slow_save):
            self.hass.bus.async_fire("follow_up_test_conditional")
            await self.hass.async_block_till_done()
        run = self.manager.data["runs"][f"{self.conditional_id}/step-1"]
        self.assertTrue(run["missing"], run)
        self.assertIn("trigger", run["variables"])
        await self.manager.tick()
        await self.tick_after(2)
        self.assertEqual(run["status"], "succeeded", run)

    async def test_real_start_after_independent_trigger_keeps_pre_action_result(self):
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.arm(self.entity_id, {"trigger": {"id": "0"}}, observed=True)
        generation = self.run_state()["id"]
        self.assertFalse(self.run_state()["missing"])
        # The automation's own start event carries what was captured before its actions.
        await self.manager.arm(self.entity_id, {}, before={}, missing={"step-1": True})
        self.assertEqual(self.run_state()["id"], generation)
        self.assertTrue(self.run_state()["missing"])
        self.assertEqual(self.run_state()["variables"], {"trigger": {"id": "0"}})

    async def test_new_trigger_with_false_conditions_still_cancels_old_run(self):
        plan = self.manager.proposal(self.conditional_id)
        plan["enabled"] = True
        plan["notify"] = False
        plan["watch_triggers"] = True
        await self.manager.save_plan(self.conditional_id, plan)
        await self.manager.arm(self.conditional_id)
        await asyncio.sleep(0.6)
        # A later trigger while the light is off: the automation itself does not start.
        self.hass.states.async_set("switch.test_light", "off")
        self.hass.bus.async_fire("follow_up_test_conditional")
        await self.hass.async_block_till_done()
        self.assertFalse(self.calls)
        run = self.manager.data["runs"][f"{self.conditional_id}/step-1"]
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["reason"], "trigger_conditions_false")

    async def test_owner_enabled_unlock_follow_up_can_still_roll_back(self):
        entity = self.manager.entity(self.entity_id)
        original = deepcopy(entity.raw_config)
        entity.raw_config["actions"] = [
            {"action": "lock.unlock", "target": {"entity_id": "lock.test_door"}}
        ]
        try:
            plan = self.manager.proposal(self.entity_id)
            self.assertFalse(plan["checkpoints"][0]["enabled"])
            plan["enabled"] = True
            plan["checkpoints"][0]["enabled"] = True
            plan["on_failure"] = "restore"
            saved = await self.manager.validate_plan(self.entity_id, plan)
            self.assertTrue(saved["checkpoints"][0]["enabled"])
        finally:
            entity.raw_config = original

    async def test_recovers_once_then_verifies(self):
        await self.arm_due()
        await self.manager.tick()
        self.assertEqual(len(self.calls), 1, self.run_state())
        self.assertEqual(self.run_state()["status"], "verifying")
        await self.due_tick()
        self.assertEqual(self.run_state()["status"], "succeeded")
        await self.due_tick()
        self.assertEqual(len(self.calls), 1)

    async def test_no_recovery_while_pir_is_occupied(self):
        await self.arm_due()
        self.hass.states.async_set("binary_sensor.test_pir", "on")
        await self.manager.tick()
        self.assertFalse(self.calls)
        self.hass.states.async_set("binary_sensor.test_pir", "off")
        self.hass.states.async_set("switch.test_ring", "on")
        await self.due_tick()
        self.assertEqual(len(self.calls), 1)

    async def test_success_without_repeating_action(self):
        await self.arm_due()
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.tick()
        self.assertEqual(self.run_state()["status"], "succeeded")
        self.assertFalse(self.calls)

    async def test_bounded_failure_and_incident(self):
        self.real_recovery = False
        await self.arm_due()
        for _ in range(5):
            await self.due_tick()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.run_state()["status"], "failed")
        incident = self.manager.data["incidents"][-1]
        self.assertEqual(incident["reason"], "attempts_exhausted")
        self.assertEqual(incident["attempts"], 2)

    async def test_new_trigger_replaces_old_generation(self):
        await self.arm_due()
        old = self.run_state()
        await self.manager.arm(self.entity_id)
        self.assertEqual(old["status"], "cancelled")
        self.assertNotEqual(old["id"], self.run_state()["id"])
        self.assertEqual(self.run_state()["attempts"], 0)
        self.assertGreater(self.run_state()["next_check"], time.time())

    async def test_disabled_automation_never_recovers(self):
        await self.arm_due()
        self.hass.states.async_set(self.entity_id, "off")
        await self.manager.tick()
        self.assertFalse(self.calls)
        self.assertEqual(self.run_state()["status"], "cancelled")

    async def test_pending_run_is_persisted_and_restored(self):
        await self.arm_due()
        await self.manager.store.async_save(self.manager.data)
        restored = FollowUpManager(self.hass, self.manager.entry)
        await restored.start()
        try:
            self.assertEqual(restored.data["runs"], self.manager.data["runs"])
            await restored.tick()
            self.assertEqual(len(self.calls), 1)
        finally:
            await restored.close()

    async def test_changed_automation_requires_review(self):
        await self.arm_due()
        entity = self.manager.entity(self.entity_id)
        original = deepcopy(entity.raw_config)
        entity.raw_config["alias"] = "Changed"
        try:
            await self.manager.refresh()
            self.assertTrue(self.manager.data["plans"][self.entity_id]["needs_review"])
            self.assertEqual(self.run_state()["status"], "cancelled")
        finally:
            entity.raw_config = original

    async def test_manual_ha_change_stops_run(self):
        await self.arm_due()
        context = Context(user_id="test-user")
        state = self.hass.states.get("switch.test_light")
        event = SimpleNamespace(
            data={"entity_id": "switch.test_light", "new_state": state}, context=context
        )
        await self.manager._state_changed(event)
        self.assertEqual(self.run_state()["status"], "cancelled")
        self.assertEqual(self.run_state()["reason"], "manual_change")

    async def test_independent_trigger_watches_failed_automation(self):
        self.plan["watch_triggers"] = True
        await self.manager.save_plan(self.entity_id, self.plan)
        self.assertFalse(
            self.manager.data["plans"][self.entity_id].get("needs_review"),
            {
                "actual_hash": fingerprint(self.manager.config(self.entity_id)),
                "config": self.manager.config(self.entity_id),
                "plan": self.manager.data["plans"][self.entity_id],
            },
        )
        # Simulate the original automation receiving a trigger but never starting its actions.
        entity = self.manager.entity(self.entity_id)
        with patch.object(entity.action_script, "async_run", new=AsyncMock(return_value=None)):
            self.hass.bus.async_fire("follow_up_test_trigger")
            await self.hass.async_block_till_done()
        self.assertFalse(self.calls)
        self.assertTrue(
            self.manager.data["runs"],
            {
                "plan": self.manager.data["plans"],
                "state": self.hass.states.get(self.entity_id).state,
                "listeners": self.hass.bus.async_listeners(),
            },
        )
        await self.due_tick()
        self.assertEqual(len(self.calls), 1)

    async def test_pir_cooldown_is_observed(self):
        self.plan["checkpoints"][0]["guards"][0]["for"] = {"seconds": 90}
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.arm_due()
        await self.manager.tick()
        self.assertFalse(self.calls)
        future = dt_util.utcnow() + timedelta(seconds=91)
        with patch("homeassistant.util.dt.utcnow", return_value=future):
            await self.due_tick()
        self.assertEqual(len(self.calls), 1)

    async def test_notification_only_after_final_failed_verification(self):
        self.real_recovery = False
        self.plan["notify"] = True
        self.plan["attempts"] = 1
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.arm_due()
        with patch(
            "custom_components.follow_up.runtime.persistent_notification.async_create"
        ) as notify:
            await self.due_tick()
            notify.assert_not_called()
            await self.due_tick()
            notify.assert_called_once()
        self.assertEqual(self.run_state()["status"], "failed")

    async def test_invalid_plan_does_not_replace_valid_plan(self):
        bad = deepcopy(self.plan)
        bad["checkpoints"][0]["checks"] = []
        with self.assertRaisesRegex(ValueError, "check_and_action_required"):
            await self.manager.save_plan(self.entity_id, bad)
        self.assertTrue(self.manager.data["plans"][self.entity_id]["checkpoints"][0]["checks"])

    async def test_recent_missed_clock_trigger_is_caught_up_once(self):
        expected = dt_util.now() - timedelta(seconds=2)
        entity = self.manager.entity(self.entity_id)
        entity.raw_config["triggers"] = [{"trigger": "time", "at": expected.strftime("%H:%M:%S")}]
        self.plan["watch_triggers"] = True
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.manager.catch_up()
        self.assertTrue(self.manager.data["runs"])
        generation = self.run_state()["id"]
        await self.manager.catch_up()
        self.assertEqual(self.run_state()["id"], generation)
        self.assertFalse(self.calls)

    async def test_report_contains_no_action_payloads(self):
        self.real_recovery = False
        await self.arm_due()
        for _ in range(5):
            await self.due_tick()
        serialized = json.dumps(self.manager.data["incidents"])
        self.assertNotIn('"actions"', serialized)
        self.assertNotIn('"variables"', serialized)

    async def other_plan(self, entity_id, **changes):
        plan = self.manager.proposal(entity_id)
        plan.update(enabled=True, notify=False, **changes)
        await self.manager.save_plan(entity_id, plan)
        return plan

    async def test_trigger_content_is_dropped_when_the_run_is_done_and_never_sent(self):
        secret = {"trigger": {"platform": "webhook", "webhook_id": "secret-hook", "json": {"a": 1}}}
        await self.manager.arm(self.entity_id, secret)
        self.assertEqual(self.run_state()["variables"], secret)
        entity = self.manager.entity(self.entity_id)
        original = deepcopy(entity.raw_config)
        entity.raw_config["triggers"] = [
            {"trigger": "webhook", "webhook_id": "secret-hook", "id": "hook", "alias": "Door bell"}
        ]
        try:
            sent = self.manager.snapshot()
        finally:
            entity.raw_config = original
        # The browser gets what it shows, not the content of the trigger.
        self.assertNotIn("secret-hook", json.dumps(sent))
        self.assertNotIn("variables", json.dumps(sent["runs"]))
        self.assertNotIn("before", json.dumps(sent["runs"]))
        key = f"{self.entity_id}/step-1"
        self.assertEqual(sent["runs"][key]["status"], "waiting")
        triggers = next(a for a in sent["automations"] if a["entity_id"] == self.entity_id)
        self.assertEqual(
            triggers["triggers"], [{"trigger": "webhook", "id": "hook", "alias": "Door bell"}]
        )
        self.assertEqual(self.manager.status(self.conditional_id), {})
        self.assertEqual(set(self.manager.status(self.entity_id)[key]), set(sent["runs"][key]))
        # Stopped, confirmed and failed runs keep their outcome only.
        await self.manager.cancel(self.entity_id, "user_cancelled")
        self.assertEqual(self.run_state()["variables"], {})
        await self.restore_mode()
        await self.manager.arm(self.entity_id, secret)
        self.assertTrue(self.run_state()["before"])
        self.hass.states.async_set("switch.test_light", "off")
        await self.due_tick()
        self.assertEqual(self.run_state()["status"], "succeeded")
        self.assertEqual(self.run_state()["variables"], {})
        self.assertEqual(self.run_state()["before"], [])
        saved = await self.manager.store.async_load()
        self.assertNotIn("secret-hook", json.dumps(saved))

    async def test_removing_the_integration_removes_stored_plans_and_reports(self):
        await self.arm_due()
        await self.manager.store.async_save(self.manager.data)
        self.assertTrue((await Store(self.hass, 1, DOMAIN).async_load())["plans"])
        await async_remove_entry(self.hass, self.manager.entry)
        self.assertIsNone(await Store(self.hass, 1, DOMAIN).async_load())
        # Installed again, nothing old is there to wake up.
        fresh = FollowUpManager(self.hass, self.manager.entry)
        await fresh.start()
        try:
            self.assertEqual(fresh.data, {"plans": {}, "runs": {}, "incidents": []})
        finally:
            await fresh.close()

    async def test_plan_that_cannot_attach_is_tried_again_before_the_owner_is_told(self):
        plan = self.manager.data["plans"][self.entity_id]
        create = "custom_components.follow_up.runtime.persistent_notification.async_create"
        dismiss = "custom_components.follow_up.runtime.persistent_notification.async_dismiss"
        paused = f"follow_up_paused_{self.entity_id}"
        not_ready = patch.object(
            self.manager, "compile_conditions", side_effect=RuntimeError("device not ready")
        )
        # A slow device at start-up: paused for now, a new try is planned, no message,
        # and a follow-up restored from before the restart is kept meanwhile.
        await self.manager.arm(self.entity_id)
        with patch(create) as told:
            with not_ready:
                await self.manager.refresh()
            self.assertTrue(plan["needs_review"])
            self.assertEqual(plan["review_error"], "RuntimeError")
            self.assertIsNotNone(self.manager.retry_unsub)
            await self.due_tick()
            self.assertEqual(self.run_state()["status"], "waiting")
            self.assertFalse(self.calls)
            # The device has arrived at the next try: monitoring resumes by itself.
            await self.manager._retry()
            told.assert_not_called()
        self.assertNotIn("needs_review", plan)
        self.assertNotIn("review_error", plan)
        self.assertIsNone(self.manager.retry_unsub)
        await self.due_tick()
        self.assertEqual(len(self.calls), 1)
        # It never arrives: after the last try the owner is told once.
        with patch(create) as told, not_ready:
            await self.manager.refresh()
            for _ in RETRY_DELAYS:
                told.assert_not_called()
                self.assertIsNotNone(self.manager.retry_unsub)
                await self.manager._retry()
            self.assertIsNone(self.manager.retry_unsub)
            told.assert_called_once()
            self.assertEqual(told.call_args.kwargs["notification_id"], paused)
            self.assertIn("could not be started", told.call_args.args[1])
        self.assertTrue(plan["needs_review"])
        self.assertEqual(self.run_state()["reason"], "validation_failed")
        # A later reload finds everything in place and withdraws the message.
        with patch(dismiss) as withdrawn:
            await self.manager.refresh()
        withdrawn.assert_any_call(self.hass, paused)
        self.assertNotIn("needs_review", plan)

    async def test_owner_is_told_when_a_changed_automation_pauses_monitoring(self):
        entity = self.manager.entity(self.entity_id)
        original = deepcopy(entity.raw_config)
        entity.raw_config["alias"] = "Changed"
        self.hass.config.language = "da"
        create = "custom_components.follow_up.runtime.persistent_notification.async_create"
        try:
            with patch(create) as told:
                await self.manager.refresh()
            told.assert_called_once()
            self.assertEqual(
                told.call_args.kwargs["notification_id"], f"follow_up_paused_{self.entity_id}"
            )
            self.assertIn("Automationen er ændret", told.call_args.args[1])
            self.assertIsNone(self.manager.retry_unsub)
        finally:
            entity.raw_config = original
        # Changed back: the saved follow-ups fit the automation again.
        await self.manager.refresh()
        self.assertNotIn("needs_review", self.manager.data["plans"][self.entity_id])

    async def test_recovery_scripts_are_released_after_use(self):
        self.real_recovery = False
        registered = len(self.hass.data[DATA_SCRIPTS])
        await self.arm_due()
        for _ in range(5):
            await self.due_tick()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.hass.data[DATA_SCRIPTS]), registered)
        self.assertFalse(self.manager.scripts)

    async def test_updates_run_one_at_a_time(self):
        self.plan["watch_triggers"] = True
        other = self.manager.proposal(self.conditional_id)
        other["enabled"] = True
        await asyncio.gather(
            self.manager.save_plan(self.entity_id, self.plan),
            self.manager.refresh(),
            self.manager.save_plan(self.conditional_id, other),
            self.manager.refresh(),
            self.manager.catch_up(),
            self.manager.delete_plan(self.conditional_id),
            self.manager.refresh(),
            self.manager.refresh(),
        )
        self.assertEqual(list(self.manager.data["plans"]), [self.entity_id])
        self.assertEqual(list(self.manager.trigger_unsubs), [self.entity_id])
        # One listener only: a trigger registers the follow-up once.
        entity = self.manager.entity(self.entity_id)
        with (
            patch.object(entity.action_script, "async_run", new=AsyncMock(return_value=None)),
            patch.object(self.manager, "arm", wraps=self.manager.arm) as arm,
        ):
            self.hass.bus.async_fire("follow_up_test_trigger")
            await self.hass.async_block_till_done()
        self.assertEqual(arm.call_count, 1)

    async def test_failing_notifier_does_not_stop_other_checks_or_saving(self):
        async def broken(call):
            raise ValueError("not a Home Assistant error")

        self.hass.services.async_register("notify", "broken", broken)
        self.real_recovery = False
        self.plan.update(notify=True, notify_action="notify.broken", attempts=1)
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.other_plan(self.conditional_id)
        await self.manager.arm(self.entity_id)
        await self.manager.arm(self.conditional_id)
        runs = self.manager.data["runs"]
        first, second = runs[f"{self.entity_id}/step-1"], runs[f"{self.conditional_id}/step-1"]
        with patch("custom_components.follow_up.runtime.persistent_notification.async_create"):
            for _ in range(2):
                first["next_check"] = second["next_check"] = 0
                await self.manager.tick()
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["reason"], "attempts_exhausted")
        # The run after it in the same check was still handled, and all of it saved.
        self.assertEqual(second["status"], "waiting")
        self.assertEqual(second["attempts"], 1)
        saved = await self.manager.store.async_load()
        self.assertEqual(saved["runs"][f"{self.entity_id}/step-1"]["status"], "failed")
        self.assertEqual(saved["incidents"][-1]["reason"], "attempts_exhausted")

    async def test_hanging_notifier_is_cut_off(self):
        async def hanging(call):
            await asyncio.Event().wait()

        self.hass.services.async_register("notify", "hanging", hanging)
        self.real_recovery = False
        self.plan.update(notify=True, notify_action="notify.hanging", attempts=1)
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.arm_due()
        with (
            patch("custom_components.follow_up.runtime.ACTION_TIMEOUT", 0.05),
            patch("custom_components.follow_up.runtime.persistent_notification.async_create"),
        ):
            await self.due_tick()
            await asyncio.wait_for(self.due_tick(), timeout=5)
        self.assertEqual(self.run_state()["status"], "failed")

    async def test_slow_device_only_holds_up_its_own_run(self):
        await self.restore_mode()
        await self.other_plan(self.conditional_id)
        self.hass.states.async_set("switch.test_light", "off")
        await self.manager.arm(self.entity_id)
        self.hass.states.async_set("switch.test_light", "on")
        await self.manager.arm(self.conditional_id)
        runs = self.manager.data["runs"]
        slow, other = runs[f"{self.entity_id}/step-1"], runs[f"{self.conditional_id}/step-1"]
        slow["next_check"] = other["next_check"] = 0
        started = []
        release = asyncio.Event()

        async def slow_restore(*args):
            started.append(args)
            await release.wait()

        with patch("custom_components.follow_up.rollback.restore", side_effect=slow_restore):
            busy = asyncio.create_task(self.manager.tick())
            for _ in range(100):
                if started and self.calls:
                    break
                await asyncio.sleep(0.01)
            # The other automation's recovery went out while the restore still hangs.
            self.assertEqual(len(started), 1)
            self.assertEqual(len(self.calls), 1)
            self.assertFalse(busy.done())
            # Later checks leave the busy run alone and keep handling the rest.
            for shift in (2, 4):
                await asyncio.wait_for(self.tick_after(shift, settle=False), timeout=5)
            self.assertEqual(len(started), 1)
            self.assertEqual(other["status"], "succeeded")
            release.set()
            await asyncio.wait_for(busy, timeout=5)
        self.assertFalse(self.manager.checking)

    async def test_idle_check_does_no_work_and_an_unchanged_run_is_not_saved(self):
        with (
            patch("custom_components.follow_up.runtime.deepcopy") as copied,
            patch.object(self.manager.store, "async_save") as saved,
        ):
            await self.manager.tick()
            copied.assert_not_called()
            saved.assert_not_called()
        self.hass.states.async_set("binary_sensor.test_pir", "on")
        await self.manager.arm(self.entity_id)
        await self.manager.tick()
        with patch.object(self.manager.store, "async_save") as saved:
            await self.manager.tick()
            saved.assert_not_called()
        self.assertEqual(self.run_state()["status"], "waiting")

    async def test_old_reports_are_removed_without_any_run_being_active(self):
        old = {"entity_id": self.entity_id, "checkpoint_id": "step-1", "status": "failed"}
        self.manager.data["incidents"] = [
            {**old, "time": time.time() - 40 * 86400},
            {**old, "time": time.time() - 60},
        ]
        await self.manager._housekeeping()
        self.assertEqual(len(self.manager.data["incidents"]), 1)

    async def test_trigger_dependent_follow_up_needs_independent_monitoring(self):
        self.plan["checkpoints"][0]["guards"] = [{"condition": "trigger", "id": "evening"}]
        with self.assertRaisesRegex(ValueError, "trigger_info_unavailable"):
            await self.manager.save_plan(self.entity_id, self.plan)
        self.plan["watch_triggers"] = True
        await self.manager.save_plan(self.entity_id, self.plan)
        # A plan saved by an older version keeps running, and the owner is told why
        # that follow-up can never act.
        self.manager.data["plans"][self.entity_id]["watch_triggers"] = False
        create = "custom_components.follow_up.runtime.persistent_notification.async_create"
        with patch(create) as told:
            await self.manager.refresh()
        told.assert_called_once()
        self.assertEqual(
            told.call_args.kwargs["notification_id"], f"follow_up_trigger_{self.entity_id}"
        )
        self.assertIn("which trigger started", told.call_args.args[1])
        self.assertNotIn("needs_review", self.manager.data["plans"][self.entity_id])

    async def test_started_listener_is_forgotten_once_it_has_run(self):
        manager = FollowUpManager(self.hass, self.manager.entry)
        with patch.object(
            type(self.hass), "is_running", new_callable=PropertyMock, return_value=False
        ):
            await manager.start()
        self.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await self.hass.async_block_till_done()
        self.assertTrue(manager.compiled)
        with self.assertNoLogs("homeassistant.core", level="ERROR"):
            await manager.close()

    async def test_disabled_time_trigger_is_not_caught_up(self):
        expected = dt_util.now() - timedelta(seconds=2)
        entity = self.manager.entity(self.entity_id)
        entity.raw_config["triggers"] = [
            {"trigger": "event", "event_type": "follow_up_test_trigger"},
            {"trigger": "time", "at": expected.strftime("%H:%M:%S"), "enabled": False},
        ]
        self.plan["watch_triggers"] = True
        await self.manager.save_plan(self.entity_id, self.plan)
        self.assertNotIn("needs_review", self.manager.data["plans"][self.entity_id])
        await self.manager.catch_up()
        self.assertFalse(self.manager.data["runs"])
        entity.raw_config["triggers"][1]["enabled"] = True
        await self.manager.save_plan(self.entity_id, self.plan)
        await self.manager.catch_up()
        self.assertTrue(self.manager.data["runs"])
        # An automation with only disabled triggers can still be started by hand:
        # nothing to listen for is not a reason to pause its follow-ups.
        entity.raw_config["triggers"] = [{**entity.raw_config["triggers"][1], "enabled": False}]
        await self.manager.save_plan(self.entity_id, self.plan)
        self.assertNotIn("needs_review", self.manager.data["plans"][self.entity_id])

    async def test_own_recovery_triggering_the_automation_does_not_reset_attempts(self):
        await self.other_plan(self.ring_id, watch_triggers=True)
        await self.manager.start()
        await self.manager.arm(self.ring_id)
        key = f"{self.ring_id}/step-1"
        generation = self.manager.data["runs"][key]["id"]
        for _ in range(8):
            self.manager.data["runs"][key]["next_check"] = 0
            await self.manager.tick()
            await self.hass.async_block_till_done()
        run = self.manager.data["runs"][key]
        # Every recovery changed the switch and so started the automation again.
        self.assertGreater(len(self.calls), 2)
        self.assertEqual(run["id"], generation)
        self.assertEqual(run["status"], "failed", run)
        self.assertEqual(run["reason"], "attempts_exhausted")
        self.assertEqual(run["attempts"], 2)
        # A change by anything else still starts a new run.
        self.hass.states.async_set("switch.test_ring", "on", {"calls": "somebody else"})
        await self.hass.async_block_till_done()
        self.assertNotEqual(self.manager.data["runs"][key]["id"], generation)

    async def test_restore_accepts_the_rounding_of_real_devices(self):
        saved = [
            {
                "entity_id": "light.test",
                "state": "on",
                "attributes": {
                    "brightness": 100,
                    "color_temp_kelvin": 2700,
                    "hs_color": [30.0, 50.0],
                    "rgb_color": [255, 191, 128],
                },
            }
        ]
        # 100/255 is 39 %, which the device reports as 99. 2700 K is 370 mired,
        # reported as 2702 K. Hue and saturation move by less than one of 254 steps.
        self.hass.states.async_set(
            "light.test",
            "on",
            {
                "brightness": 99,
                "color_temp_kelvin": 2702,
                "hs_color": [30.7, 50.2],
                "rgb_color": [255, 193, 128],
            },
        )
        self.assertTrue(matches(self.hass, saved))
        for wrong in (
            {"brightness": 110},
            {"color_temp_kelvin": 2750},
            {"hs_color": [40.0, 50.0]},
            {"rgb_color": [255, 191, 160]},
        ):
            self.hass.states.async_set("light.test", "on", {**saved[0]["attributes"], **wrong})
            self.assertFalse(matches(self.hass, saved), wrong)
        self.hass.states.async_set("light.test", "off", saved[0]["attributes"])
        self.assertFalse(matches(self.hass, saved))

    async def test_as_many_follow_ups_can_be_saved_as_can_be_suggested(self):
        step = self.plan["checkpoints"][0]
        self.plan["checkpoints"] = [
            {**deepcopy(step), "id": f"step-{index}"} for index in range(MAX_CHECKPOINTS)
        ]
        await self.manager.save_plan(self.entity_id, self.plan)
        self.assertEqual(
            len(self.manager.data["plans"][self.entity_id]["checkpoints"]), MAX_CHECKPOINTS
        )
        self.plan["checkpoints"].append({**deepcopy(step), "id": "one-too-many"})
        with self.assertRaisesRegex(ValueError, "invalid_checkpoint_count"):
            await self.manager.save_plan(self.entity_id, self.plan)


if __name__ == "__main__":
    unittest.main()
