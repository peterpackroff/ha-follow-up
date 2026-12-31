"""Persistent, generation-scoped verification and bounded recovery."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

from homeassistant.components import automation, persistent_notification
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_STATE_CHANGED
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition, trigger
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import rollback
from .analyzer import OWNER_MUST_ENABLE, as_list, fingerprint, needs_trigger, suggest
from .const import (
    ACTION_TIMEOUT,
    DEFAULTS,
    DOMAIN,
    MAX_CHECKPOINTS,
    MAX_WAIT,
    RETRY_DELAYS,
    TERMINAL,
)

LOGGER = logging.getLogger(__name__)
# The independent trigger and the real automation report the same event this close together.
SAME_TRIGGER_SECONDS = 0.5


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "as_dict"):
        return _jsonable(value.as_dict())
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


# What the panel shows of a run. Trigger content (webhook payloads and ids,
# calendar entries, spoken sentences) and state snapshots never leave the server.
RUN_SUMMARY = ("entity_id", "checkpoint_id", "status", "reason", "attempts")
# What the panel needs to name a trigger; e.g. a webhook id is not among it.
TRIGGER_LABEL = ("id", "alias", "trigger", "platform", "at", "event", "offset", "entity_id", "to")


def _trigger_labels(triggers):
    result = []
    for item in as_list(triggers):
        if not isinstance(item, dict):
            continue
        label = {key: item[key] for key in TRIGGER_LABEL if key in item}
        if "triggers" in item:
            label["triggers"] = _trigger_labels(item["triggers"])
        result.append(label)
    return result


def _scrub(run):
    """A finished run keeps its outcome, not the trigger content or the snapshot."""
    run["variables"] = {}
    run["before"] = []


def validate_settings(value):
    result = {**DEFAULTS, **value}
    if result["on_failure"] not in {"repeat", "restore"}:
        raise ValueError("invalid_on_failure")
    for key, low, high in (
        ("interval", 5, 86400),
        ("attempts", 1, 1000),
        ("retention_days", 1, 365),
        ("settle_seconds", 1, 300),
    ):
        number = result[key]
        if (
            isinstance(number, bool)
            or not isinstance(number, (int, float))
            or not low <= number <= high
            or int(number) != number
        ):
            raise ValueError(f"invalid_{key}")
        result[key] = int(number)
    for key in ("notify", "stop_on_manual", "watch_triggers"):
        if not isinstance(result[key], bool):
            raise ValueError(f"invalid_{key}")
    action = result.get("notify_action", "")
    if not isinstance(action, str) or (action and not re.fullmatch(r"notify\.[a-z0-9_]+", action)):
        raise ValueError("invalid_notify_action")
    return result


class FollowUpManager:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.defaults = validate_settings(dict(entry.options))
        self.store = Store(hass, 1, DOMAIN)
        self.data = {"plans": {}, "runs": {}, "incidents": []}
        self.unsubs = []
        self.started_unsub = None
        self.trigger_unsubs = {}
        self.compiled = {}
        self.scripts = {}
        # Plans are loaded, saved, deleted and attached by one caller at a time.
        self.update_lock = asyncio.Lock()
        self.checking = {}
        self.retries = 0
        self.retry_unsub = None
        self.closed = False
        self.last_arm = {}
        self.arm_locks = {}
        self.rollback_targets = {}
        self.restore_tasks = {}

    def entities(self):
        component = self.hass.data.get(automation.DATA_COMPONENT)
        return list(component.entities) if component else []

    def entity(self, entity_id):
        return next((e for e in self.entities() if e.entity_id == entity_id), None)

    def config(self, entity_id):
        entity = self.entity(entity_id)
        return deepcopy(entity.raw_config) if entity and entity.raw_config else None

    def status(self, entity_id=None):
        """Run states without trigger content, snapshots or contexts."""
        return {
            key: {k: run.get(k) for k in RUN_SUMMARY}
            for key, run in self.data["runs"].items()
            if entity_id is None or run["entity_id"] == entity_id
        }

    def snapshot(self):
        self._prune()
        return _jsonable(
            {
                "plans": self.data["plans"],
                "runs": self.status(),
                "incidents": self.data["incidents"],
                "defaults": self.defaults,
                "automations": [
                    {
                        "entity_id": e.entity_id,
                        "id": e.unique_id,
                        "name": e.name,
                        "triggers": _trigger_labels(
                            (e.raw_config or {}).get(
                                "triggers", (e.raw_config or {}).get("trigger", [])
                            )
                        ),
                    }
                    for e in self.entities()
                ],
            }
        )

    def changed(self):
        if not self.closed:
            self.store.async_delay_save(lambda: self.data, 1)

    def _prune(self):
        """Drop incident reports past their retention; return whether any went."""
        cutoff = time.time() - self.defaults["retention_days"] * 86400
        kept = [i for i in self.data["incidents"] if i["time"] >= cutoff][-500:]
        changed = len(kept) != len(self.data["incidents"])
        self.data["incidents"] = kept
        return changed

    async def _housekeeping(self, _now=None):
        if self._prune():
            self.changed()

    async def start(self):
        saved = await self.store.async_load()
        if saved:
            self.data = {key: saved.get(key, default) for key, default in self.data.items()}
        for run in self.data["runs"].values():
            if run["status"] in TERMINAL:
                _scrub(run)
        self._prune()
        self.unsubs.extend(
            [
                self.hass.bus.async_listen("automation_triggered", self._automation_started),
                self.hass.bus.async_listen("automation_reloaded", self._automations_reloaded),
                self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed),
                async_track_time_interval(self.hass, self.tick, timedelta(seconds=1)),
                async_track_time_interval(self.hass, self._housekeeping, timedelta(hours=1)),
            ]
        )
        if self.hass.is_running:
            await self.refresh()
            await self.catch_up()
        else:
            self.started_unsub = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._started
            )

    async def _started(self, _event):
        # A one-shot listener removes itself; removing it again later logs an error.
        self.started_unsub = None
        await self.refresh()
        await self.catch_up()

    async def close(self):
        self.closed = True
        async with self.update_lock:
            for task in self.restore_tasks.values():
                task.cancel()
            if self.restore_tasks:
                await asyncio.gather(*self.restore_tasks.values(), return_exceptions=True)
            if self.started_unsub:
                self.started_unsub()
                self.started_unsub = None
            if self.retry_unsub:
                self.retry_unsub()
                self.retry_unsub = None
            for unsub in [*self.unsubs, *self.trigger_unsubs.values()]:
                unsub()
            self.unsubs.clear()
            self.trigger_unsubs.clear()
            for script in list(self.scripts.values()):
                await script.async_stop()
            await self.store.async_save(self.data)

    async def compile_conditions(self, conditions):
        configs = [
            await condition.async_validate_condition_config(self.hass, cv.CONDITION_SCHEMA(c))
            for c in as_list(conditions)
        ]
        return await condition.async_conditions_from_config(self.hass, configs, LOGGER, "Follow Up")

    async def validate_plan(self, entity_id, plan):
        config = self.config(entity_id)
        if not config:
            raise ValueError("automation_not_found")
        plan = validate_settings(deepcopy(plan))
        if not isinstance(plan.get("enabled"), bool):
            raise ValueError("invalid_enabled")
        checkpoints = plan.get("checkpoints")
        if not isinstance(checkpoints, list) or not 1 <= len(checkpoints) <= MAX_CHECKPOINTS:
            raise ValueError("invalid_checkpoint_count")
        ids = set()
        for checkpoint in checkpoints:
            checkpoint_id = checkpoint.get("id")
            if (
                not isinstance(checkpoint_id, str)
                or checkpoint_id in ids
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", checkpoint_id)
            ):
                raise ValueError("invalid_checkpoint_id")
            ids.add(checkpoint_id)
            if not isinstance(checkpoint.get("enabled"), bool):
                raise ValueError("invalid_checkpoint_enabled")
            for key in ("delay", "guard_delay"):
                value = checkpoint.get(key, 0)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not 0 <= value <= 604800
                ):
                    raise ValueError("invalid_delay")
                checkpoint[key] = float(value)
            if checkpoint["enabled"] and (
                not checkpoint.get("checks") or not checkpoint.get("actions")
            ):
                raise ValueError("check_and_action_required")
            await self.compile_conditions(checkpoint.get("guards", []))
            await self.compile_conditions(checkpoint.get("checks", []))
            if checkpoint.get("actions"):
                await async_validate_actions_config(
                    self.hass, cv.SCRIPT_SCHEMA(checkpoint["actions"])
                )
        if plan["enabled"] and not any(c["enabled"] for c in checkpoints):
            raise ValueError("enabled_checkpoint_required")
        if self._blind(plan):
            raise ValueError("trigger_info_unavailable")
        if plan["on_failure"] == "restore":
            self.restore_targets(entity_id, plan)
        plan["source_hash"] = fingerprint(config)
        plan.pop("needs_review", None)
        plan.pop("review_error", None)
        return plan

    @staticmethod
    def _blind(plan):
        """An enabled follow-up asks which trigger fired, but nothing can tell it.

        Only the independent trigger listener supplies that; the automation's own
        start event does not carry it, so such a follow-up would wait for ever.
        """
        return bool(
            plan.get("enabled")
            and not plan.get("watch_triggers")
            and any(
                c.get("enabled") and needs_trigger([c.get("guards"), c.get("checks")])
                for c in plan.get("checkpoints", [])
            )
        )

    async def save_plan(self, entity_id, plan):
        async with self.update_lock:
            plan = await self.validate_plan(entity_id, plan)
            await self.cancel(entity_id, "settings_changed")
            self.data["plans"][entity_id] = plan
            await self.store.async_save(self.data)
            await self._refresh({entity_id})

    async def delete_plan(self, entity_id):
        async with self.update_lock:
            await self.cancel(entity_id, "removed")
            self.data["plans"].pop(entity_id, None)
            await self.store.async_save(self.data)
            await self._refresh({entity_id})

    async def refresh(self):
        async with self.update_lock:
            await self._refresh()

    def _detach(self, entity_id):
        if unsub := self.trigger_unsubs.pop(entity_id, None):
            unsub()
        for key in [key for key in self.compiled if key[0] == entity_id]:
            del self.compiled[key]
        self.rollback_targets.pop(entity_id, None)

    async def _attach(self, entity_id, plan):
        """Attach one plan; return why it stays paused, or None when it does not."""
        config = self.config(entity_id)
        if not config:
            return "automation_not_found"
        if fingerprint(config) != plan.get("source_hash"):
            return "configuration_changed"
        if not plan.get("enabled"):
            return None
        if plan.get("on_failure") == "restore":
            self.rollback_targets[entity_id] = self.restore_targets(entity_id, plan)
        top = await self.compile_conditions(config.get("conditions", config.get("condition", [])))
        for checkpoint in plan["checkpoints"]:
            if checkpoint["enabled"]:
                self.compiled[(entity_id, checkpoint["id"])] = (
                    await self.compile_conditions(checkpoint.get("guards", [])),
                    await self.compile_conditions(checkpoint["checks"]),
                    await async_validate_actions_config(
                        self.hass, cv.SCRIPT_SCHEMA(checkpoint["actions"])
                    ),
                )
        if plan.get("watch_triggers"):
            configs = await trigger.async_validate_trigger_config(
                self.hass,
                cv.TRIGGER_SCHEMA(as_list(config.get("triggers", config.get("trigger")))),
            )

            async def observed(variables, context=None, *, target=entity_id, check=top):
                if not self.hass.states.is_state(target, "on"):
                    return
                if self._own_action(target, context):
                    return
                # An automation which has just started may already have made
                # its own conditions false; that is not a rejected trigger.
                if check(variables) or self.just_started(target):
                    await self.arm(target, variables, context, observed=True)
                else:
                    await self.cancel(target, "trigger_conditions_false")

            unsub = await trigger.async_initialize_triggers(
                self.hass,
                configs,
                observed,
                DOMAIN,
                entity_id,
                lambda level, message, *args, **kwargs: LOGGER.log(level, message, *args),
                variables={"this": self.hass.states.get(entity_id)},
            )
            if unsub:
                self.trigger_unsubs[entity_id] = unsub
            elif any(item.get("enabled", True) is not False for item in configs):
                raise ValueError("trigger_attach_failed")
        return None

    async def _refresh(self, only=None, *, retry=False):
        """Attach all plans, or only the named ones. The caller holds update_lock."""
        if self.closed:
            return
        targets = [e for e in self.data["plans"] if only is None or e in only]
        attached = {
            *self.trigger_unsubs,
            *(key[0] for key in self.compiled),
            *self.rollback_targets,
        }
        for entity_id in attached if only is None else only:
            self._detach(entity_id)
        failed = {}
        for entity_id in targets:
            plan = self.data["plans"][entity_id]
            try:
                problem = await self._attach(entity_id, plan)
            except Exception as err:  # Isolation: one invalid automation cannot stop other plans.
                problem = type(err).__name__
                LOGGER.warning("Follow Up could not attach %s (%s)", entity_id, problem)
            if problem is None:
                # Also a plan paused earlier resumes once it can be attached again.
                plan.pop("needs_review", None)
                plan.pop("review_error", None)
                continue
            self._detach(entity_id)
            plan["needs_review"] = True
            if problem == "configuration_changed":
                plan.pop("review_error", None)
                await self.cancel(entity_id, "configuration_changed")
            else:
                # Possibly temporary (a device or the automation not ready yet).
                plan["review_error"] = problem
                failed[entity_id] = (
                    "configuration_changed"
                    if problem == "automation_not_found"
                    else "validation_failed"
                )
        if not retry:
            self.retries = 0
        if self.retry_unsub:
            self.retry_unsub()
            self.retry_unsub = None
        waiting = self.retries < len(RETRY_DELAYS) and any(
            plan.get("enabled") and plan.get("review_error") for plan in self.data["plans"].values()
        )
        if waiting:
            self.retry_unsub = async_call_later(self.hass, RETRY_DELAYS[self.retries], self._retry)
            self.retries += 1
        else:
            # No further try is planned: the runs of plans that stay paused end here.
            for entity_id, plan in self.data["plans"].items():
                if plan.get("review_error"):
                    await self.cancel(entity_id, failed.get(entity_id, "validation_failed"))
        for entity_id in targets if only is None else only:
            self._report(entity_id, waiting)
        self.changed()

    async def _retry(self, _now=None):
        """Try the plans again which could not be attached; the others are left alone."""
        async with self.update_lock:
            await self._refresh(
                {e for e, plan in self.data["plans"].items() if plan.get("review_error")},
                retry=True,
            )

    def _report(self, entity_id, retrying):
        """Tell the owner when monitoring is paused or cannot work; withdraw it otherwise."""
        plan = self.data["plans"].get(entity_id) or {}
        paused = bool(plan.get("enabled") and plan.get("needs_review"))
        state = self.hass.states.get(entity_id)
        name = state.name if state else entity_id
        danish = getattr(self.hass.config, "language", "en").startswith("da")
        url = f"/follow-up?automation={entity_id}"
        changed = not plan.get("review_error")
        notices = {
            # While attaching is still being retried there is nothing to report yet.
            "paused": paused and (changed or not retrying),
            "trigger": not paused and self._blind(plan),
        }
        texts = {
            "paused": (
                f"{name}: Follow Up er sat på pause for denne automation. "
                + ("Automationen er ændret." if changed else "Overvågningen kunne ikke startes.")
                + f" [Gennemgå og gem opfølgningerne]({url}) for at fortsætte."
                if danish
                else f"{name}: Follow Up is paused for this automation. "
                + ("The automation has changed." if changed else "Monitoring could not be started.")
                + f" [Review and save the follow-ups]({url}) to resume."
            ),
            "trigger": (
                f"{name}: En opfølgning afhænger af, hvilken trigger der startede automationen, "
                "men den uafhængige overvågning af triggere er slået fra, så den kan aldrig køre. "
                f"[Åbn opfølgningerne]({url}), og slå «Overvåg automationens triggere "
                "uafhængigt» til under Flere indstillinger."
                if danish
                else f"{name}: A follow-up depends on which trigger started the automation, but "
                "independent trigger monitoring is switched off, so it can never run. "
                f"[Open the follow-ups]({url}) and switch on “Independently monitor the "
                "automation’s triggers” under More settings."
            ),
        }
        try:
            for kind, wanted in notices.items():
                notification_id = f"follow_up_{kind}_{entity_id}"
                if wanted:
                    persistent_notification.async_create(
                        self.hass,
                        texts[kind],
                        title=f"Follow Up: {name}",
                        notification_id=notification_id,
                    )
                else:
                    persistent_notification.async_dismiss(self.hass, notification_id)
        except Exception as err:  # Reporting must never stop the plans from being attached.
            LOGGER.warning("Follow Up could not update its notification (%s)", type(err).__name__)

    async def _automations_reloaded(self, _event):
        await self.refresh()

    def restore_targets(self, entity_id, plan):
        # Derive from the original automation, never trust submitted undo targets.
        proposed = self.proposal(entity_id)["checkpoints"]

        def resolve(value):
            return er.async_validate_entity_id(er.async_get(self.hass), value)

        result = {}
        for checkpoint in plan["checkpoints"]:
            if not checkpoint.get("enabled"):
                continue
            original = next((c for c in proposed if c["source"] == checkpoint.get("source")), None)
            # Needing the owner's consent does not make a path irreversible.
            if not original or set(original.get("warnings", [])) - {OWNER_MUST_ENABLE}:
                raise ValueError("rollback_unavailable")
            result[checkpoint["id"]] = rollback.targets(original["rollback_actions"], resolve)
        return result

    def capture_before(self, entity_id):
        return {
            key: rollback.capture(self.hass, targets)
            for key, targets in self.rollback_targets.get(entity_id, {}).items()
        }

    def result_missing(self, entity_id, variables=None):
        """Checkpoints whose expected result is absent right now."""
        try:
            return {
                checkpoint_id: not checks(variables or {})
                for (target, checkpoint_id), (_, checks, _) in self.compiled.items()
                if target == entity_id
            }
        except Exception:  # Unknown is safe: the scheduled check still decides.
            return {}

    def just_started(self, entity_id):
        """The original automation started its actions for this very trigger."""
        previous = self.last_arm.get(entity_id)
        return bool(
            previous and not previous[1] and time.monotonic() - previous[0] < SAME_TRIGGER_SECONDS
        )

    def _own_action(self, entity_id, context):
        """This trigger was caused by one of our own recovery or restore actions.

        Starting a new run for it would reset the attempt count on every round.
        """
        if context is None:
            return False
        for run in self.data["runs"].values():
            ours = {run.get("recovery_context"), *run.get("chain", [])} - {None}
            if run["entity_id"] == entity_id and ours & {context.id, context.parent_id}:
                if context.id not in ours:
                    # What the automation does in that round belongs to the same chain.
                    run["chain"] = [*run.get("chain", []), context.id][-10:]
                return True
        return False

    @callback
    def _automation_started(self, event):
        entity_id = event.data.get("entity_id")
        if entity_id in self.data["plans"] and not self._own_action(entity_id, event.context):
            # Synchronous bus callback: capture before the action script executes.
            before = self.capture_before(entity_id)
            missing = self.result_missing(entity_id)
            self.hass.async_create_task(
                self.arm(
                    entity_id, {}, event.context, observed=False, before=before, missing=missing
                )
            )

    async def arm(
        self,
        entity_id,
        variables=None,
        context=None,
        *,
        observed=False,
        started=None,
        before=None,
        missing=None,
    ):
        # Taken before any waiting: a slow disk must not make one trigger look like two.
        arrived = time.monotonic()
        if before is None:
            # Catch-up runs cannot reconstruct states from before an outage.
            before = self.capture_before(entity_id) if started is None else {}
        if missing is None:
            missing = self.result_missing(entity_id, variables) if started is None else {}
        async with self.arm_locks.setdefault(entity_id, asyncio.Lock()):
            plan = self.data["plans"].get(entity_id)
            if (
                not plan
                or not plan.get("enabled")
                or plan.get("needs_review")
                or not self.hass.states.is_state(entity_id, "on")
            ):
                return
            # The independent trigger and the real automation describe the same event.
            # Keep the independent trigger's variables, but always reset on a new trigger.
            previous = self.last_arm.get(entity_id)
            if (
                previous
                and previous[1] != observed
                and arrived - previous[0] < SAME_TRIGGER_SECONDS
            ):
                if observed:
                    for run in self.data["runs"].values():
                        if run["entity_id"] == entity_id and run["status"] not in TERMINAL:
                            run["variables"] = _jsonable(variables or {})
                else:
                    for run in self.data["runs"].values():
                        if run["entity_id"] == entity_id and run["status"] not in TERMINAL:
                            run["before"] = before.get(run["checkpoint_id"], [])
                            # Captured before the actions ran, like the snapshot.
                            run["missing"] = run.get("missing", False) or missing.get(
                                run["checkpoint_id"], False
                            )
                self.last_arm.pop(entity_id, None)
                self.changed()
                return
            await self.cancel(entity_id, "retriggered")
            self.last_arm[entity_id] = (arrived, observed)
            now = started if started is not None else time.time()
            generation = uuid4().hex
            for checkpoint in plan["checkpoints"]:
                if not checkpoint.get("enabled"):
                    continue
                key = f"{entity_id}/{checkpoint['id']}"
                self.data["runs"][key] = {
                    "id": generation,
                    "entity_id": entity_id,
                    "checkpoint_id": checkpoint["id"],
                    "status": "waiting",
                    "started": now,
                    "ready_since": None,
                    # Set once the original action is expected; starts the retry window.
                    "due": None,
                    # The result has been seen absent, so its appearance is a real change.
                    "missing": missing.get(checkpoint["id"], False),
                    "result_since": None,
                    "next_check": now + checkpoint.get("delay", 0) + plan["interval"],
                    "attempts": 0,
                    "variables": _jsonable(variables or {}),
                    "context_id": context.id if context else None,
                    "recovery_context": None,
                    "last_error": None,
                    "history": [],
                    "before": before.get(checkpoint["id"], []),
                }
            await self.store.async_save(self.data)

    async def cancel(self, entity_id, reason):
        for key, run in list(self.data["runs"].items()):
            if run["entity_id"] != entity_id or run["status"] in TERMINAL:
                continue
            run["status"] = "cancelled"
            run["reason"] = reason
            run["finished"] = time.time()
            _scrub(run)
            if script := self.scripts.get(key):
                await script.async_stop()
            if task := self.restore_tasks.get(key):
                task.cancel()
        self.changed()

    async def _state_changed(self, event):
        entity_id = event.data.get("entity_id")
        new = event.data.get("new_state")
        if entity_id in self.data["plans"] and (not new or new.state != "on"):
            await self.cancel(entity_id, "automation_disabled")
            return
        if not new or not event.context.user_id:
            return
        for run in list(self.data["runs"].values()):
            if run["status"] in TERMINAL:
                continue
            plan = self.data["plans"].get(run["entity_id"], {})
            if not plan.get("stop_on_manual"):
                continue
            if event.context.id in {
                run.get("context_id"),
                run.get("recovery_context"),
            } or event.context.parent_id in {run.get("context_id"), run.get("recovery_context")} - {
                None
            }:
                continue
            checkpoint = next(
                (c for c in plan.get("checkpoints", []) if c["id"] == run["checkpoint_id"]), {}
            )
            referenced = set()
            for check in checkpoint.get("checks", []):
                referenced.update(condition.async_extract_entities(check))
            if entity_id in referenced:
                await self.cancel(run["entity_id"], "manual_change")

    def _current(self, key, run):
        return (
            not self.closed and self.data["runs"].get(key) is run and run["status"] not in TERMINAL
        )

    async def tick(self, _now=None):
        if self.closed or not self.hass.is_running:
            return
        # Runs still busy from an earlier tick (a slow device) are left to finish.
        due = [
            (key, run)
            for key, run in self.data["runs"].items()
            if run["status"] not in TERMINAL and self.checking.get(key) is not run
        ]
        if not due:
            return
        now = time.time()
        # One task per run: a slow device or notifier only holds up its own run.
        changed = await asyncio.gather(*(self._check(key, run, now) for key, run in due))
        if any(changed) and not self.closed:
            await self.store.async_save(self.data)

    async def _check(self, key, run, now):
        """Check one run; return whether it changed and must be saved."""
        self.checking[key] = run
        before = deepcopy(run)
        try:
            await self._check_run(key, run, now)
        except Exception as err:
            run["last_error"] = type(err).__name__
            LOGGER.warning(
                "Follow Up verification failed for %s (%s)", run["entity_id"], type(err).__name__
            )
            await self.finish(run, "failed", "verification_error")
        finally:
            if self.checking.get(key) is run:
                del self.checking[key]
        return run != before

    async def _check_run(self, key, run, now):
        plan = self.data["plans"].get(run["entity_id"])
        if plan and plan.get("review_error") and self.retry_unsub:
            # Attaching is being tried again; the run is kept until that is settled.
            return
        if (
            not plan
            or not plan.get("enabled")
            or plan.get("needs_review")
            or not self.hass.states.is_state(run["entity_id"], "on")
        ):
            await self.cancel(run["entity_id"], "disabled")
            return
        compiled = self.compiled.get((run["entity_id"], run["checkpoint_id"]))
        if not compiled:
            return
        guards, checks, actions = compiled
        checkpoint = next(c for c in plan["checkpoints"] if c["id"] == run["checkpoint_id"])
        restoring = run.get("restoring", False)
        confirmed = (
            rollback.matches(self.hass, run.get("before", []))
            if restoring
            else checks(run["variables"])
        )
        # Every run has a deadline: a stale one (long wait, HA downtime) is closed
        # instead of acting. A recovery already sent still gets its verification.
        if run["status"] != "verifying" and now >= self._deadline(run, plan, checkpoint):
            if run.get("due") is None:
                # Its conditions never applied, so nothing was expected: no incident.
                run["status"], run["reason"], run["finished"] = "cancelled", "expired", now
                _scrub(run)
            elif confirmed:
                await self._confirm(run, now, restoring)
            else:
                await self.finish(run, "failed", "expired")
            return
        ready = restoring or guards(run["variables"])
        if not ready:
            run["ready_since"] = None
            run["status"] = "waiting"
        elif run["ready_since"] is None:
            run["ready_since"] = now
            run["next_check"] = max(run["next_check"], now + checkpoint.get("guard_delay", 0))
        expected = run["started"] + checkpoint.get("delay", 0)
        if (
            run.get("due") is None
            and ready
            and now >= max(expected, run["ready_since"] + checkpoint.get("guard_delay", 0))
        ):
            run["due"] = now
        if not restoring:
            # Result first: guards only decide whether a recovery may be sent. Once
            # the result has been reached it stays a success, even if somebody
            # changes it back or the conditions stop applying. A result which was
            # there all along only counts from the moment the action is due.
            if not confirmed:
                run["missing"] = True
                run["result_since"] = None
            elif run["status"] == "waiting" and (
                run.get("due") is not None or (run.get("missing") and now >= expected)
            ):
                if run.get("result_since") is None:
                    run["result_since"] = now
                # Same patience as after a recovery: ignore a state that flips back.
                if now - run["result_since"] >= plan["settle_seconds"]:
                    await self._confirm(run, now, restoring)
                    return
        if not ready or now < run["next_check"]:
            return
        if confirmed:
            await self._confirm(run, now, restoring)
            return
        if run["status"] == "verifying":
            if run["attempts"] >= plan["attempts"]:
                await self.finish(run, "failed", "attempts_exhausted")
                return
            run["status"] = "waiting"
            run["next_check"] = run["last_attempt"] + plan["interval"]
            return
        if run["attempts"] >= plan["attempts"]:
            await self.finish(run, "failed", "attempts_exhausted")
            return
        if not self._current(key, run):
            return
        if plan.get("on_failure") == "restore":
            if not run.get("before"):
                await self.finish(run, "failed", "rollback_snapshot_missing")
                return
            run["restoring"] = True
        run["attempts"] += 1
        run["last_attempt"] = now
        run["status"] = "verifying"
        run["next_check"] = now + plan["settle_seconds"]
        context = Context(parent_id=run.get("context_id"))
        run["recovery_context"] = context.id
        run.setdefault("history", []).append(
            {
                "time": now,
                "result": "rollback_attempt" if run.get("restoring") else "recovery_attempt",
                "attempt": run["attempts"],
            }
        )
        # Persist before side effects: a restart must not replay an unrecorded attempt.
        await self.store.async_save(self.data)
        if not self._current(key, run):
            return
        if run.get("restoring"):
            task = self.hass.async_create_task(rollback.restore(self.hass, run["before"], context))
            self.restore_tasks[key] = task
            try:
                await asyncio.wait_for(task, timeout=ACTION_TIMEOUT)
            except (HomeAssistantError, TimeoutError) as err:
                run["last_error"] = type(err).__name__
            except asyncio.CancelledError:
                if self._current(key, run):
                    raise
            finally:
                self.restore_tasks.pop(key, None)
            if self._current(key, run):
                run["next_check"] = max(run["next_check"], time.time() + plan["settle_seconds"])
            self.changed()
            return
        script = Script(
            self.hass,
            actions,
            f"Follow Up {run['entity_id']}",
            DOMAIN,
            script_mode="single",
            logger=LOGGER,
            log_exceptions=False,
        )
        self.scripts[key] = script
        try:
            await asyncio.wait_for(
                script.async_run(run["variables"], context), timeout=ACTION_TIMEOUT
            )
        except (HomeAssistantError, TimeoutError) as err:
            run["last_error"] = type(err).__name__
            run["history"].append(
                {
                    "time": time.time(),
                    "result": "action_error",
                    "attempt": run["attempts"],
                    "error": type(err).__name__,
                }
            )
        finally:
            self.scripts.pop(key, None)
            # Home Assistant keeps every script registered until it is unloaded.
            await script.async_unload()
        if self._current(key, run):
            run["next_check"] = max(run["next_check"], time.time() + plan["settle_seconds"])
            self.changed()

    @staticmethod
    def _deadline(run, plan, checkpoint):
        if run.get("due") is None:
            return run["started"] + checkpoint.get("delay", 0) + MAX_WAIT
        # All attempts with their verification, plus one spare round for timer drift.
        return run["due"] + (plan["attempts"] + 1) * (plan["interval"] + plan["settle_seconds"])

    async def _confirm(self, run, now, restoring):
        run.setdefault("history", []).append(
            {"time": now, "result": "expected_state", "attempt": run["attempts"]}
        )
        await self.finish(run, "succeeded", "rolled_back" if restoring else "expected_state")

    async def finish(self, run, status, reason):
        run["status"], run["reason"], run["finished"] = status, reason, time.time()
        incident = {
            k: run.get(k)
            for k in ("entity_id", "checkpoint_id", "status", "reason", "attempts", "last_error")
        }
        incident["time"] = run["finished"]
        incident["history"] = deepcopy(run.get("history", []))
        self.data["incidents"].append(incident)
        self._prune()
        _scrub(run)
        self.changed()
        plan = self.data["plans"].get(run["entity_id"], {})
        if status != "failed" or not plan.get("notify"):
            return
        entity = self.hass.states.get(run["entity_id"])
        name = entity.name if entity else run["entity_id"]
        danish = getattr(self.hass.config, "language", "en").startswith("da")
        report_url = f"/follow-up?automation={run['entity_id']}"
        message = (
            f"{name}: Målet blev ikke bekræftet. [Åbn hændelsesrapporten]({report_url})."
            if danish
            else f"{name}: The expected outcome was not confirmed. [Open the incident report]({report_url})."
        )
        try:
            persistent_notification.async_create(
                self.hass,
                message,
                title=f"Follow Up: {name}",
                notification_id=f"follow_up_{run['entity_id']}_{run['checkpoint_id']}",
            )
            if action := plan.get("notify_action"):
                domain, service = action.split(".", 1)
                await asyncio.wait_for(
                    self.hass.services.async_call(
                        domain,
                        service,
                        {
                            "title": f"Follow Up: {name}",
                            "message": message,
                            "data": {"url": report_url, "clickAction": report_url},
                        },
                        blocking=True,
                    ),
                    timeout=ACTION_TIMEOUT,
                )
        except Exception as err:  # Any notifier error or delay must not stop the checks.
            LOGGER.warning("Follow Up notification was not delivered (%s)", type(err).__name__)

    async def catch_up(self):
        """Recover ordinary daily time triggers missed during a short HA outage.

        Other trigger types need a persisted run or a user-defined condition;
        historical events which HA never received cannot be reconstructed.
        """
        async with self.update_lock:
            await self._catch_up()

    async def _catch_up(self):
        now = dt_util.now()
        for entity_id, plan in list(self.data["plans"].items()):
            if (
                not plan.get("enabled")
                or not plan.get("watch_triggers")
                or plan.get("needs_review")
            ):
                continue
            config = self.config(entity_id) or {}
            top = await self.compile_conditions(
                config.get("conditions", config.get("condition", []))
            )
            for item in as_list(config.get("triggers", config.get("trigger"))):
                if (
                    not isinstance(item, dict)
                    or item.get("trigger", item.get("platform")) != "time"
                ):
                    continue
                if item.get("weekday"):
                    continue
                if item.get("enabled", True) is not True:
                    # Disabled, or decided by a template: the automation may not run.
                    continue
                for at in as_list(item.get("at")):
                    if not isinstance(at, str) or not re.fullmatch(r"\d\d:\d\d(?::\d\d)?", at):
                        continue
                    clock = dt_util.parse_time(at)
                    if clock is None:
                        continue
                    expected = now.replace(
                        hour=clock.hour, minute=clock.minute, second=clock.second, microsecond=0
                    )
                    lag = (now - expected).total_seconds()
                    if not 0 <= lag <= plan["interval"] * plan["attempts"]:
                        continue
                    runs = [r for r in self.data["runs"].values() if r["entity_id"] == entity_id]
                    if any(r["started"] >= expected.timestamp() for r in runs):
                        continue
                    variables = {
                        "trigger": {
                            "platform": "time",
                            "id": item.get("id", "0"),
                            "now": now.isoformat(),
                        }
                    }
                    if top(variables):
                        await self.arm(entity_id, variables, started=expected.timestamp())

    def proposal(self, entity_id):
        config = self.config(entity_id)
        if not config:
            raise ValueError("automation_not_found")

        def resolve_entity(entity_id):
            try:
                return er.async_validate_entity_id(er.async_get(self.hass), entity_id)
            except Exception:
                return entity_id

        return suggest(config, self.defaults, resolve_entity)
