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
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.follow_up import ws_get, ws_propose, ws_save
from custom_components.follow_up.analyzer import fingerprint, infer_checks, seconds, suggest
from custom_components.follow_up.const import DEFAULTS
from custom_components.follow_up.runtime import FollowUpManager, validate_settings
from homeassistant import bootstrap, loader
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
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
        for handler in (ws_get, ws_propose, ws_save):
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
            if self.real_recovery:
                self.hass.states.async_set("switch.test_light", "off", context=call.context)

        self.hass.states.async_set("switch.test_light", "on")
        self.hass.states.async_set("binary_sensor.test_pir", "off")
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
            ],
        }
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, self.hass))
        self.hass.services.async_register("switch", "turn_off", recovery)
        await self.hass.async_start()
        await self.hass.async_block_till_done()
        entities = {e.unique_id: e.entity_id for e in self.hass.data["automation"].entities}
        self.entity_id = entities["follow_up_test"]
        self.conditional_id = entities["follow_up_test_conditional"]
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

    async def tick_after(self, seconds, manager=None):
        """Tick as if this many seconds had passed (a wait, or HA being down)."""
        real = time.time
        with patch(
            "custom_components.follow_up.runtime.time.time", side_effect=lambda: real() + seconds
        ):
            await (manager or self.manager).tick()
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


if __name__ == "__main__":
    unittest.main()
