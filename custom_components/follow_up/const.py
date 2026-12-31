"""Shared configuration for Follow Up."""

DOMAIN = "follow_up"
VERSION = "0.1.4"
PANEL = "follow-up"
MODULE_URL = f"/follow_up/frontend/follow-up.js?v={VERSION}"
DEFAULTS = {
    "interval": 120,
    "attempts": 60,
    "notify": True,
    "notify_action": "",
    "retention_days": 30,
    "stop_on_manual": True,
    "watch_triggers": True,
    "settle_seconds": 5,
    "on_failure": "repeat",
}
TERMINAL = {"succeeded", "failed", "cancelled"}
# A run still waiting for its conditions this long after its earliest expected
# time is dropped instead of acting on a stale trigger.
MAX_WAIT = 86400
# One limit for what the generator may suggest and what can be saved.
MAX_CHECKPOINTS = 64
# Seconds a recovery, a restore or a notification may take.
ACTION_TIMEOUT = 60
# A plan which could not be attached (slow device at start-up) is tried again
# after these pauses before the owner is told that monitoring is paused.
RETRY_DELAYS = (15, 30, 60, 120, 300)
