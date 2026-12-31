"""Shared configuration for Follow Up."""

DOMAIN = "follow_up"
VERSION = "0.1.3"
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
