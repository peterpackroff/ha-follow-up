# Local verification

## Version 0.1.4

The remaining medium and low findings of the screening. Local Docker verification now
includes 52 runtime tests and 13 analyzer tests (the full 65-case suite passed),
plus 21 DOM tests. Lint, format and the frontend syntax check passed. The panel was
not opened in a browser for this version.

The new tests prove, in the test installation:

- What a trigger carried (a webhook id and payload) and the state snapshot are removed
  from a run when it is confirmed, failed or stopped; they are not in what is sent to
  the browser, where a trigger is reduced to what names it. Removing the integration
  removes the stored file, and a new installation starts empty.
- A plan which cannot be attached is tried again and resumes by itself, and a follow-up
  already waiting is kept meanwhile; only after the
  last try is the owner notified once. A changed automation notifies at once, in the
  language of the installation, and the pause ends when the automation fits again.
- A recovery script is released from Home Assistant's script registry after use.
- Saves, a delete, reloads and a catch-up started together leave one plan with one
  trigger listener, and a trigger registers one follow-up.
- A notification service which raises an error that is not a Home Assistant error does
  not stop the other follow-ups of the same check, and everything is saved. A notification
  service which never answers is cut off.
- A restore that hangs holds up only its own follow-up: the other automation's recovery
  goes out meanwhile, later checks leave the busy one alone and handle the rest.
- A check with nothing to do copies and saves nothing; an unchanged waiting run is not
  saved again; old reports are removed without any run being active.
- A follow-up which asks which trigger fired cannot be saved without independent trigger
  monitoring, and an already saved one makes a notification while the plan keeps running.
- The one-time start-up listener is not removed a second time (no error in the log).
- Odd automation data (text or nothing where a mapping belongs, a single or broken
  `choose`) gives drafts, not an error. Six two-way branches give 64 suggestions, which
  can all be saved; a 65th follow-up is refused; seven branches are refused when suggesting.
- A disabled time trigger is not caught up after a restart, an enabled one is; an
  automation with only disabled triggers does not pause its follow-ups.
- A recovery which itself triggers the automation keeps its run and reaches the attempt
  limit; a change made by something else still starts a new run.
- Nothing after a `stop` on a path is followed up.
- The optional notification field in the settings form is a suggested value and stays
  empty when it is emptied.
- A restored light is accepted with the rounding of whole per cent, whole mireds and
  254-step hue and saturation; larger differences are still a failed restore.
- In the panel: a follow-up can be added without `crypto.randomUUID`; a failed load is
  not repeated at every state change and is tried again after the pause; the status
  poll asks only for the open automation's runs and rests while the page is hidden or
  no automation is open; a late answer for another automation never replaces the plan
  being edited or its unsaved changes; an error code from the server is shown in
  Danish; the JSON text field follows the visual editor.

Run against the previous code, the five new panel tests failed, and so did the new
backend tests for each finding except four which cannot run against it and rest on
reading the code (the hanging notifier, one update at a time, removal, the automatic
new try). Two reloads started together did not collide in the test installation with
the previous code either, because nothing in its reload yields to other work; the
collision needs a trigger or condition type that does. The restore
tolerance is shown by arithmetic only (2700 K is 370 mired, which is 2702 K; 100 of 255
is 39 per cent, which is 99): no lamp was measured.

Not tested: real devices and notification services, a real slow start-up, real plain
http in a browser, removal through the Devices & services page itself.

## Version 0.1.3

Four safety fixes in the runtime and the generator. Local Docker verification now
includes 35 runtime tests and eight analyzer tests (the full 43-case suite passed),
plus 16 DOM tests (one new: the note on a follow-up the owner must enable and the
expiry reason are shown in Danish and English). Lint, format and the frontend
syntax check passed. The panel was not opened in a browser for this version: the
only frontend changes are two new texts per language, one reworded note and the
cache version.

The new tests prove, against reported device state in the test installation:

- A result which has been reached ends the follow-up even when the automation's
  own conditions stop applying ("turn off if the light is on"); switching the
  device back hours later repeats nothing.
- A result seen during the wait before the first scheduled check is a success once
  it has been reported for the device response time; a manual change afterwards
  does not repeat the action. A state that flips back within the response time is
  not a success, and the scheduled recovery still runs.
- A result that was already present before the action was due (light off before a
  light-on, wait, light-off sequence has started) is not taken as success.
  A result that is unchanged when the action is due is confirmed at once.
- A follow-up still waiting for its conditions after 24 hours is dropped without
  acting and without an incident report.
- A pending follow-up restored at start-up three days later is closed as failed with
  the reason "expired" and sends no recovery; after a short restart it still recovers.
  A recovery sent before the deadline still gets its verification.
- A trigger listener which sees the conditions as false because the automation has
  just acted does not unregister the new follow-up, and that follow-up is then
  confirmed from the state captured before the actions ran; a later trigger with
  false conditions still stops the old one. The captured state is also kept when
  the independent trigger registered the follow-up first.
- Suggestions that unlock, open or disarm (service and device actions) are never
  enabled automatically, alone or among other targets; lock and close suggestions
  still are. An unlock follow-up enabled by the owner can still use rollback.

Not tested: real locks, covers, alarm panels or heating; timing of real devices;
a real multi-day outage (the tests shift the clock). The trigger-listener case was
reproduced in the test installation, where the service handler acts immediately;
how often it occurs with real devices is unknown.

## Version 0.1.2

The simplified panel was checked in a real, isolated HA 2026.12.1 installation:
source-generated PIR outcomes show friendly device names; advanced editors stay
collapsed; durations show minutes/hours; both failure modes can be selected and
saved. The mobile viewport was checked at 390 × 844. Existing stored rules are
not rewritten just to improve their labels.

Local Docker verification includes 22 runtime tests and seven analyzer tests
(the full 28-case suite passed, followed by all seven analyzer cases after the
multi-target fix), plus 15 DOM tests covering the panel and native menu adapters.
The real automation event test proves snapshot capture occurs before its first
service call. Restore tests cover device feedback, bounded failure, persistence,
missing historical snapshots, irreversible actions being rejected, and cancelling
an in-flight restore on a new trigger. Multi-target checks verify earlier actions
cannot overwrite another target's later final state. Native trigger context is
supplied from source metadata without modifying the source automation.

These are checks of reported device state. Physical lights, PIRs, covers, locks
and climate hardware on the owner's installation have not been tested. Generic
script/trace instrumentation and undoing external effects are not implemented.

To reproduce the frontend regressions locally:

```powershell
docker run --rm -e FOLLOW_UP_TEST_PACKAGE=/tmp/follow-up-menu-test/package.json --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint sh node:22-alpine -c 'npm install --prefix /tmp/follow-up-menu-test --no-audit --no-fund jsdom@26.1.0 && node --test /work/tests/test_menu.mjs /work/tests/test_panel.mjs'
```

All development, lint, packaging and tests run locally in Docker. GitHub Actions
are intentionally absent. Home Assistant itself is not built from source.

## Runtime used

- Home Assistant Core **2026.12.1**, official stable container.
- Image digest: `sha256:fabc5f84d03dec802ed41cf744f6b66440d5b02a93ab5760d30e6b18d0abd630`.
- Python 3.14; tests use Home Assistant's real automation, condition, trigger,
  script and storage helpers. No real household devices or production HA server
  are used by the automated tests.

## Reproduce from the project directory in PowerShell

Run the runtime tests with a read-only source mount:

```powershell
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint python ghcr.io/home-assistant/home-assistant:2026.12.1 -m unittest discover -s /work/tests -v
```

Lint and formatting checks use the project configuration rather than HA's own
container-level lint configuration. The source mount can remain read-only:

```powershell
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint sh ghcr.io/home-assistant/home-assistant:2026.12.1 -c 'python -m pip install --quiet --root-user-action=ignore ruff && ruff check --no-cache --config /work/pyproject.toml /work/custom_components /work/tests && ruff format --check --config /work/pyproject.toml /work/custom_components /work/tests'
```

The frontend is plain browser ES modules; it needs no npm install or bundling:

```powershell
docker run --rm --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint sh node:22-alpine -c 'node --input-type=module --check < /work/custom_components/follow_up/frontend/follow-up.js && node --input-type=module --check < /work/custom_components/follow_up/frontend/messages.js'
```

Build the manual installation ZIP and SHA-256 file in the project directory:

```powershell
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 --mount "type=bind,source=$($PWD.Path),target=/work" --entrypoint python ghcr.io/home-assistant/home-assistant:2026.12.1 /work/tests/package.py
```

The package builder parses Python and JSON, includes only the integration's
`.py`, `.js` and `.json` files and the named documentation/license files, and
verifies ZIP integrity. It excludes Git history, tests, credentials, HA storage,
database files, logs, caches and local container configuration.

## Behavior covered

The suite covers PIR state waits and sustained cooldowns; branch guards;
unsupported actions remaining disabled; numeric limits; a successful device
correction followed by verification; no repeat when already correct; no action
while occupied; a fixed failure limit and incident report; reset on retrigger;
respect for disabled automations; restored pending runs; source changes requiring
review; manual HA user changes stopping a run; an independent trigger when the
original automation never starts its actions; notification only after the final
verification fails; recent missed daily clock triggers being caught up once;
denial of the public management API to non-administrators; success registered
as soon as the result has been reported for the device response time; no repeat
after a later manual change; deadlines for waiting and for retrying, including
start-up after a long outage; a just-started automation not being unregistered
by its own trigger; unlock, open and disarm suggestions staying disabled; trigger
content being dropped and kept from the browser; clean-up at removal; automatic new
tries and a notification when monitoring is paused; released recovery scripts; one
update at a time; a failing or hanging notifier; one slow follow-up not delaying the
others; no work while idle; disabled time triggers; own recoveries not restarting a
run; stopping at `stop`; odd automation data; one limit for suggesting and saving;
and the rounding of restored light values.

## Browser checks

An isolated local HA installation was created in Docker with test input helpers.
The integration was installed using **Devices & services → Add integration**.
The tests exercised global setup, the Follow Up sidebar, generated PIR controls,
saving altered interval/attempt values, a condition-only inspection, and the
additional automation-list menu item navigating to the selected automation.

A real end-to-end local PIR test deliberately left the original automation in
its state-wait step with the PIR already off. Follow Up detected the missing
light-off result, dispatched one corrective action, confirmed the helper was off,
and recorded the attempt in its incident report. This used HA helpers, not a
physical light or PIR sensor. Test settings were then restored to defaults.

The UI was checked at a 390 × 844 phone viewport: no horizontal page overflow,
native action/condition editors were available, and the condition-only check
worked. Frontend configuration translations are loaded even when entering
directly through the sidebar.

## Still requires testing by the owner

### Version 0.1.1 menu regression checks

The menu adapter now uses the native `ha-md-menu-item` with a `headline` slot
and `clickAction` for Material menus, `ha-list-item` for button menus, and
`ha-dropdown-item` for newer dropdown menus. The contracts were checked against
Home Assistant's frontend source. DOM regression tests cover pointer/keyboard
navigation to the selected automation, an already-rendered picker inside shadow
roots, repeated updates, replacement menus, upgrade from an incompatible old
item, admin gating, unsaved editors, and release/cache version consistency.

Run the menu tests entirely inside Docker (npm dependencies stay inside the
temporary container, not in the host project):

```powershell
docker run --rm -e FOLLOW_UP_TEST_PACKAGE=/tmp/follow-up-menu-test/package.json --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint sh node:22-alpine -c 'npm install --prefix /tmp/follow-up-menu-test --no-audit --no-fund jsdom@26.1.0 && node --test /work/tests/test_menu.mjs'
```

The owner reported a configured integration with no menu entry on the phone.
The updated adapter has not yet been verified on that physical phone. The DOM
checks do not claim a completed Companion App or real-device test.

### Physical and external checks

Physical Raspberry Pi/ARM hardware, the phone Companion App itself, real PIR
cooldowns, real lights, mobile push delivery and future HA frontend versions have
not been tested. The isolated browser check does not claim those results.
Official HACS default-catalog inclusion has not been requested. An integration
repository can be used as a HACS custom repository independently of that listing.
