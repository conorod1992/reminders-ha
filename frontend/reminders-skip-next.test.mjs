import assert from "node:assert/strict";
import test from "node:test";

class FakeHTMLElement {
  attachShadow() { this.shadowRoot = {}; return this.shadowRoot; }
  toggleAttribute() {}
}
const registry = new Map();
globalThis.HTMLElement = FakeHTMLElement;
globalThis.customElements = {
  define: (name, ctor) => registry.set(name, ctor),
  get: (name) => registry.get(name),
};
await import("../custom_components/reminders/frontend/reminders-panel.js");
const Panel = customElements.get("reminders-management-panel");

function setup() {
  const panel = new Panel();
  const cancel = {};
  const confirm = { disabled: false };
  const dialog = {
    closeCount: 0,
    showModal() {},
    close() { this.closeCount++; },
    querySelector(selector) { return { ".cancel": cancel, ".confirm": confirm }[selector]; },
    querySelectorAll() { return [confirm]; },
    set innerHTML(value) { this.markup = value; },
  };
  panel.shadowRoot = { querySelector: () => dialog };
  panel._formatDate = (value) => value;
  panel._load = async () => true;
  panel._dialogError = (_dialog, error) => panel._showError(error);
  panel._showError = (error) => { panel.lastError = error; };
  panel._confirmSkip({ id: "series", due: "2026-10-26T10:00:00Z" });
  return { panel, dialog, confirm };
}

test("a rejected skip stays open, reports its failure and permits retry", async () => {
  const { panel, dialog, confirm } = setup();
  const failure = new Error("Could not save skip");
  panel._call = async () => { throw failure; };
  await confirm.onclick();
  assert.equal(dialog.closeCount, 0);
  assert.equal(confirm.disabled, false);
  assert.equal(panel.lastError, failure);
});

test("skip is committed once despite a failed post-action refresh", async () => {
  const { panel, dialog, confirm } = setup();
  let calls = 0;
  panel._call = async (name, payload) => {
    assert.equal(name, "skip_next");
    assert.equal(payload.reminder_id, "series");
    calls++;
  };
  panel._load = async () => { throw new Error("Temporary list outage"); };
  await confirm.onclick();
  assert.equal(calls, 1);
  assert.equal(dialog.closeCount, 1);
  assert.match(panel.lastError.message, /Temporary list outage/);
  assert.equal(confirm.disabled, false);
});

test("skip cannot be submitted twice while the first request is pending", async () => {
  const { panel, dialog, confirm } = setup();
  let resolve;
  let calls = 0;
  panel._call = async () => {
    calls++;
    await new Promise((done) => { resolve = done; });
  };
  const first = confirm.onclick();
  const second = confirm.onclick();
  assert.equal(calls, 1);
  resolve();
  await Promise.all([first, second]);
  assert.equal(calls, 1);
  assert.equal(dialog.closeCount, 1);
});


for (const rejected of [false, true]) {
  test("late skip " + (rejected ? "error" : "success") + " cannot affect a replacement dialog", async () => {
    const { panel, dialog, confirm } = setup();
    let finish;
    panel._call = () => new Promise((resolve, reject) => {
      finish = () => rejected ? reject(new Error("Earlier action failed")) : resolve();
    });
    const first = confirm.onclick();
    dialog.close();
    panel._showDialog(dialog);
    finish();
    await first;
    assert.equal(dialog.closeCount, 1);
    assert.equal(panel.lastError, undefined);
  });
}

test("multiple snooze choices cannot submit two requests before the first settles", async () => {
  const { panel, dialog } = setup();
  const actions = [];
  let finish;
  const waiting = new Promise((resolve) => { finish = resolve; });
  panel._call = async (action, data) => {
    actions.push([action, data]);
    await waiting;
  };
  dialog._snoozeOccurrenceId = "selected";
  const first = panel._doSnooze(dialog, {id: "item"}, {duration_seconds: 600});
  const second = panel._doSnooze(dialog, {id: "item"}, {duration_seconds: 1800});
  finish();
  await Promise.all([first, second]);
  assert.deepEqual(actions, [["snooze", {reminder_id: "item", occurrence_id: "selected", duration_seconds: 600}]]);
  assert.equal(dialog.closeCount, 1);
});

test("a successful deletion stays committed when a refresh fails", async () => {
  const { panel, dialog, confirm } = setup();
  panel._confirmDelete({ id: "item" });
  let calls = 0, actionError;
  panel._call = async () => { calls++; };
  panel._load = async () => { throw new Error("Refresh failed"); };
  panel._dialogError = (_, error) => { actionError = error; };
  await Promise.all([confirm.onclick(), confirm.onclick()]);
  assert.equal(calls, 1);
  assert.equal(dialog.closeCount, 1);
  assert.equal(actionError, undefined);
  assert.match(panel.lastError.message, /Refresh failed/);
});
