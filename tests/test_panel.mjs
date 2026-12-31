import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
const require = createRequire(process.env.FOLLOW_UP_TEST_PACKAGE || import.meta.url);
const { JSDOM } = require("jsdom");
const root = new URL("../custom_components/follow_up/frontend/", import.meta.url);
const dataModule = (source) => `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
let counter = 0;
async function fixture(language = "en") {
  const dom = new JSDOM("<!doctype html><body></body>", { url: "http://ha.test/follow-up?automation=automation.hall" });
  for (const key of ["window", "document", "customElements", "HTMLElement", "CustomEvent", "location", "history"]) globalThis[key] = dom.window[key];
  let source = await readFile(new URL("follow-up.js", root), "utf8");
  for (const module of ["messages", "menu", "summary"]) source = source.replace(new RegExp(`"\\./${module}\\.js\\?v=[^"]+"`), JSON.stringify(dataModule(await readFile(new URL(`${module}.js`, root), "utf8"))));
  await import(`${dataModule(source)}#${counter++}`);
  const plan = { enabled: false, interval: 120, attempts: 60, notify: true, checkpoints: [{ id: "step-1", name: "action/0/choose/4/12", enabled: true, source: "action/0/choose/4/12", delay: 28800, guard_delay: 0, guards: [{ condition: "trigger", id: "evening" }], checks: [{ condition: "state", entity_id: "light.hall", state: "off" }], actions: [{ action: "light.turn_off", target: { entity_id: "light.hall" } }] }] };
  const panel = document.createElement("follow-up-panel");
  panel.hass = { language, locale: { language }, config: { time_zone: "Europe/Copenhagen" }, states: { "light.hall": { attributes: { friendly_name: "Hall light" } } } };
  panel.entityId = "automation.hall"; panel.plan = structuredClone(plan);
  panel.data = { automations: [{ entity_id: panel.entityId, name: "Hall", triggers: [{ trigger: "time", at: "22:00:00", id: "evening" }] }], plans: {}, runs: {}, incidents: [] };
  document.body.append(panel); panel.render();
  return { dom, panel, plan, close() { panel.remove(); dom.window.close(); } };
}
test("default screen hides technical paths and native editors but explains the device outcome", async () => {
  const f = await fixture(); const root = f.panel.shadowRoot;
  assert.match(root.textContent, /Turn off: Hall light/);
  assert.match(root.textContent, /Hall light: Off/);
  assert.doesNotMatch(root.textContent, /action\/0\/choose|28800|Missing trigger/);
  assert.equal(root.querySelectorAll("ha-automation-condition,ha-automation-action,textarea").length, 0);
  assert.deepEqual(f.panel.plan.checkpoints, f.plan.checkpoints, "presentation must not rewrite saved rules");
  f.close();
});
test("opening details supplies actual source trigger IDs to native editors", async () => {
  const f = await fixture();
  const details = [...f.panel.shadowRoot.querySelectorAll("details")].find((item) => item.querySelector("summary")?.textContent === "Adjust this follow-up");
  details.open = true; details.dispatchEvent(new f.dom.window.Event("toggle"));
  assert.match(details.textContent, /Started by Time 22:00/);
  let context;
  const request = new f.dom.window.Event("context-request", { bubbles: true, composed: true });
  request.context = "automationTriggers"; request.callback = (value) => { context = value; };
  details.dispatchEvent(request);
  assert.equal(context.options[0].id, "evening");
  assert.equal(context.select({}, ["evening"]), false, "source automation is never mutated");
  const wait = [...details.querySelectorAll("input")].find((input) => input.getAttribute("aria-label") === "Wait after the automation starts");
  assert.equal(wait.value, "8"); wait.value = "9"; wait.dispatchEvent(new f.dom.window.Event("input"));
  assert.equal(f.panel.plan.checkpoints[0].delay, 32400);
  f.close();
});
test("failure mode is explicit, defaults to repeat and preserves checkpoints when changed", async () => {
  const f = await fixture("da");
  const mode = f.panel.shadowRoot.querySelector('select[aria-label="Hvis resultatet mangler"]');
  assert.equal(mode.value, "repeat"); mode.value = "restore"; mode.dispatchEvent(new f.dom.window.Event("change"));
  assert.equal(f.panel.plan.on_failure, "restore");
  assert.match(f.panel.shadowRoot.textContent, /Gendan de berørte enheders gemte tilstand/);
  assert.deepEqual(f.panel.plan.checkpoints, f.plan.checkpoints);
  f.close();
});
test("a follow-up the owner must enable says so, and an expired run has a reason, in both languages", async () => {
  const { messages } = await import(dataModule(await readFile(new URL("messages.js", root), "utf8")));
  for (const [language, text] of [["en", /never enabled automatically/], ["da", /aktiveres aldrig automatisk/]]) {
    const f = await fixture(language);
    Object.assign(f.panel.plan.checkpoints[0], { enabled: false, warnings: ["owner_must_enable"] });
    f.panel.render();
    assert.match(f.panel.shadowRoot.textContent, text);
    assert.notEqual(messages[language].expired, undefined);
    assert.notEqual(messages[language].expired, messages[language === "en" ? "da" : "en"].expired);
    f.close();
  }
});
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (f, label) => [...f.panel.shadowRoot.querySelectorAll("button")].find((item) => item.textContent === label);
test("adding a follow-up works on plain http, where crypto.randomUUID does not exist", async () => {
  const f = await fixture();
  const original = Object.getOwnPropertyDescriptor(globalThis, "crypto");
  Object.defineProperty(globalThis, "crypto", { value: {}, configurable: true });
  try {
    button(f, "Add follow-up").click(); await settle();
    button(f, "Add follow-up").click(); await settle();
  } finally { if (original) Object.defineProperty(globalThis, "crypto", original); else delete globalThis.crypto; }
  const ids = f.panel.plan.checkpoints.map((item) => item.id);
  assert.equal(ids.length, 3);
  assert.equal(new Set(ids).size, 3);
  for (const id of ids) assert.match(id, /^[a-zA-Z0-9_-]{1,64}$/);
  f.close();
});
test("a failed load is remembered instead of being repeated at every state change", async () => {
  const f = await fixture();
  let calls = 0;
  const hass = { ...f.panel.hass, callWS: async () => { calls++; throw new Error("offline"); } };
  f.panel.data = undefined;
  f.panel.hass = hass; await settle(); await settle();
  assert.equal(calls, 1);
  for (let i = 0; i < 20; i++) f.panel.hass = hass;
  await settle();
  assert.equal(calls, 1);
  f.panel.retryAt = Date.now() - 1;
  f.panel.hass = hass; await settle(); await settle();
  assert.equal(calls, 2, "it tries again after the pause");
  f.close();
});
test("status polling asks only for the open automation's runs and rests while the page is hidden", async () => {
  const f = await fixture(); const sent = [];
  f.panel.hass = { ...f.panel.hass, callWS: async (message) => { sent.push(message); return { runs: { "automation.hall/step-1": { entity_id: "automation.hall", checkpoint_id: "step-1", status: "verifying", attempts: 1 } } }; } };
  const hidden = (value) => Object.defineProperty(document, "hidden", { value, configurable: true });
  f.panel.data.runs = { "automation.other/step-1": { entity_id: "automation.other", checkpoint_id: "step-1", status: "waiting", attempts: 0 }, "automation.hall/old": { entity_id: "automation.hall", checkpoint_id: "old", status: "waiting", attempts: 0 } };
  hidden(true); await f.panel.refreshStatus();
  assert.equal(sent.length, 0);
  hidden(false); await f.panel.refreshStatus();
  assert.deepEqual(sent, [{ type: "follow_up/status", entity_id: "automation.hall" }]);
  assert.deepEqual(Object.keys(f.panel.data.runs).sort(), ["automation.hall/step-1", "automation.other/step-1"]);
  assert.match(f.panel.shadowRoot.querySelector("#run-status").textContent, /Verifying/);
  f.panel.entityId = null; await f.panel.refreshStatus();
  assert.equal(sent.length, 1, "nothing is fetched on the overview");
  f.close();
});
test("a late answer for another automation never replaces the plan being edited", async () => {
  const f = await fixture(); const answer = {};
  f.panel.hass = { ...f.panel.hass, callWS: (message) => message.type === "follow_up/get"
    ? Promise.resolve({ automations: [], plans: {}, runs: {}, incidents: [] })
    : new Promise((resolve) => { answer[message.entity_id] = () => resolve({ ...structuredClone(f.plan), marker: message.entity_id }); }) };
  history.pushState(null, "", "/follow-up?automation=automation.a"); const first = f.panel.load(); await settle();
  history.pushState(null, "", "/follow-up?automation=automation.b"); const second = f.panel.load(); await settle();
  answer["automation.b"](); await second;
  f.panel.dirty = true;
  answer["automation.a"](); await first;
  assert.equal(f.panel.entityId, "automation.b");
  assert.equal(f.panel.plan.marker, "automation.b");
  assert.equal(f.panel.dirty, true, "unsaved changes survive the late answer");
  f.panel.dirty = false; f.close();
});
test("errors are explained in the owner's language and the text field follows the visual editor", async () => {
  const f = await fixture("da");
  f.panel.hass = { ...f.panel.hass, callWS: async () => { throw { code: "invalid_configuration", message: "invalid_delay" }; } };
  button(f, "Gem").click(); await settle(); await settle();
  assert.match(f.panel.shadowRoot.querySelector("#message").textContent, /mellem 0 sekunder og 7 dage/);
  f.panel.hass = { ...f.panel.hass, callWS: async () => { throw { code: "invalid_configuration", message: "something_new" }; } };
  button(f, "Gem").click(); await settle(); await settle();
  assert.match(f.panel.shadowRoot.querySelector("#message").textContent, /Opsætningen er ikke gyldig/);
  customElements.define("ha-automation-condition", class extends HTMLElement {});
  const details = [...f.panel.shadowRoot.querySelectorAll("details")].find((item) => item.querySelector("summary")?.textContent === "Tilpas denne opfølgning");
  details.open = true; details.dispatchEvent(new f.dom.window.Event("toggle"));
  const editor = details.querySelectorAll("ha-automation-condition")[1];
  const text = editor.closest("section").querySelector("textarea");
  assert.match(text.value, /"state": "off"/);
  editor.dispatchEvent(new f.dom.window.CustomEvent("value-changed", { detail: { value: [{ condition: "state", entity_id: "light.hall", state: "on" }] } }));
  assert.equal(f.panel.plan.checkpoints[0].checks[0].state, "on");
  assert.match(text.value, /"state": "on"/, "editing the text now cannot bring the old value back");
  f.panel.dirty = false; f.close();
});
