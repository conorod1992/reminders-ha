import assert from "node:assert/strict";
import test from "node:test";

class FakeHTMLElement {
  attachShadow() {
    this.shadowRoot = { querySelector: () => null, querySelectorAll: () => [] };
    return this.shadowRoot;
  }
  toggleAttribute() {}
}
const registry = new Map();
globalThis.HTMLElement = FakeHTMLElement;
globalThis.customElements = {
  define: (name, constructor) => registry.set(name, constructor),
  get: (name) => registry.get(name),
};

await import("../custom_components/reminders/frontend/reminders-panel.js");
const Panel = customElements.get("reminders-management-panel");

test("Retry now reschedules a failed one-time reminder immediately", async () => {
  const panel = new Panel();
  const calls = [];
  panel._call = async (command, payload) => { calls.push({ command, payload }); };
  panel._load = async () => { calls.push({ command: "reload" }); };
  const before = Date.now();
  await panel._retryFailed({ id: "failed-one-off" });
  const after = Date.now();
  assert.equal(calls[0].command, "snooze");
  assert.equal(calls[0].payload.reminder_id, "failed-one-off");
  const due = Date.parse(calls[0].payload.due);
  assert.ok(due >= before && due <= after);
  assert.equal(calls[1].command, "reload");
});

test("Retry now reports an error instead of silently ignoring it", async () => {
  const panel = new Panel();
  panel._call = async () => { throw new Error("service unavailable"); };
  panel._load = async () => { throw new Error("should not reload"); };
  panel._showError = (error) => { panel.reported = error.message; };
  await panel._retryFailed({ id: "failed-one-off" });
  assert.equal(panel.reported, "service unavailable");
});


test("repeated Retry clicks send one request per reminder and release after failure", async () => {
  const panel = new Panel();
  const calls = [];
  let finish;
  const waiting = new Promise((resolve) => { finish = resolve; });
  panel._call = async (_command, payload) => {
    calls.push(payload.reminder_id);
    await waiting;
    if (calls.length === 2) throw new Error("Offline");
  };
  panel._showError = () => {};
  panel._load = async () => true;
  const first = panel._retryFailed({ id: "one" });
  const duplicate = panel._retryFailed({ id: "one" });
  const independent = panel._retryFailed({ id: "two" });
  finish();
  await Promise.all([first, duplicate, independent]);
  assert.deepEqual(calls, ["one", "two"]);
  await panel._retryFailed({ id: "one" });
  assert.deepEqual(calls, ["one", "two", "one"]);
});


test("Done, Dismiss and external choices send distinct commands with the selected occurrence", async () => {
  const panel = new Panel();
  const calls = [];
  panel._hass = { callWS: async (message) => { calls.push(message); } };
  panel._load = async () => true;
  const reminder = { id: "series" };
  await panel._complete(reminder, "one");
  await panel._acknowledge(reminder, "two");
  await panel._externalAction(reminder, "three", "collected");
  assert.deepEqual(calls, [
    { type: "reminders/complete", reminder_id: "series", occurrence_id: "one" },
    { type: "reminders/acknowledge", reminder_id: "series", occurrence_id: "two" },
    { type: "reminders/external_action", reminder_id: "series", occurrence_id: "three", external_action_id: "collected" },
  ]);
});
