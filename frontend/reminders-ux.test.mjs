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
const Panel = registry.get("reminders-management-panel");

test("dirty-form snapshot tracks only editable state and native rules", () => {
  const panel = new Panel();
  const fields = [
    { name: "title", value: "Take bins out", type: "text" },
    { name: "manual", type: "checkbox", checked: false },
    { name: "state_entity", type: "hidden", value: "sensor.original" },
    { name: "disabled", type: "text", value: "ignored", disabled: true },
  ];
  const targets = { name: "notify_targets", type: "select-multiple", multiple: true,
    selectedOptions: [{ value: "notify.phone" }], value: "notify.phone" };
  fields.push(targets);
  const form = { querySelectorAll: () => fields };
  const original = panel._formSnapshot(form);
  fields[2].value = "sensor.changed";
  assert.notEqual(panel._formSnapshot(form), original);
  fields[2].value = "sensor.original";
  fields[3].value = "changed";
  assert.equal(panel._formSnapshot(form), original);
  fields[1].checked = true;
  assert.notEqual(panel._formSnapshot(form), original);
  fields[1].checked = false;
  targets.selectedOptions.push({ value: "notify.backup" });
  assert.notEqual(panel._formSnapshot(form), original);
  targets.selectedOptions.pop();
  form._nativeRules = { activation: [{ trigger: "state", entity_id: "light.room" }] };
  const nativeSnapshot = panel._formSnapshot(form);
  form._nativeRules.activation.push({ trigger: "event", event_type: "changed" });
  assert.notEqual(panel._formSnapshot(form), nativeSnapshot);
});

function makeSaveFixture() {
  const panel = new Panel();
  const errorHost = {
    textContent: "",
    classList: { add() {}, remove() {} },
    scrollIntoView() {},
  };
  const save = { disabled: false };
  const form = {
    _saving: false,
    elements: {
      activation_type: { value: "time" },
      title: { value: "Get bins" },
      message: { value: "" },
      acknowledgement_policy: { value: "default" },
      quiet_hours_policy: { value: "respect" },
      delivery_mode: { value: "default" },
      allow_manual_completion: { checked: false },
      expires_after_preset: { value: "" },
      deliver_when_enabled: { checked: false },
      complete_when_enabled: { checked: false },
      escalation_enabled: { checked: false },
      repeat: { checked: false },
      date: { value: "2026-12-01" },
      time: { value: "12:00" },
    },
    querySelector: (selector) => ({
      "[type=submit]": save,
      ".form-error": errorHost,
    })[selector],
    querySelectorAll: () => [],
  };
  const dialog = { closeCount: 0, close() { this.closeCount++; } };
  return { panel, form, dialog, save, errorHost };
}

test("one Save mutation is sent when a user double-submits", async () => {
  const { panel, form, dialog, save } = makeSaveFixture();
  let resolve;
  let requests = 0;
  panel._call = async () => {
    requests++;
    await new Promise((done) => { resolve = done; });
  };
  panel._load = async () => true;
  const first = panel._saveReminder(dialog, form, null);
  const second = panel._saveReminder(dialog, form, null);
  assert.equal(requests, 1);
  assert.equal(save.disabled, true);
  resolve();
  await Promise.all([first, second]);
  assert.equal(requests, 1);
  assert.equal(dialog.closeCount, 1);
  assert.equal(save.disabled, false);
});

test("a committed Save stays successful when list refresh fails", async () => {
  const { panel, form, dialog, errorHost } = makeSaveFixture();
  let mutations = 0;
  panel._call = async () => { mutations++; };
  panel._load = async () => { throw new Error("Connection temporarily lost"); };
  panel._showError = (error) => { panel.lastError = error; };
  await panel._saveReminder(dialog, form, null);
  assert.equal(mutations, 1);
  assert.equal(dialog.closeCount, 1);
  assert.equal(errorHost.textContent, "");
  assert.match(panel.lastError.message, /Connection temporarily lost/);
});

test("dialogs expose their title and restore keyboard focus after closing", () => {
  const panel = new Panel();
  let focused = 0;
  panel.shadowRoot = { activeElement: { focus() { focused++; } } };
  const handlers = new Map();
  const dialog = {
    label: null,
    querySelector: () => ({ textContent: "Edit reminder" }),
    setAttribute(name, value) { if (name === "aria-label") this.label = value; },
    addEventListener(name, handler) { handlers.set(name, handler); },
    showModal() { this.open = true; },
  };
  panel._showDialog(dialog);
  assert.equal(dialog.label, "Edit reminder");
  assert.equal(dialog.open, true);
  dialog.open = false;
  handlers.get("close")();
  assert.equal(focused, 1);
});

test("delivery test feedback includes partial success rather than hiding healthy channels", async () => {
  const panel = new Panel();
  panel._preferencesPayload = () => ({
    channels: ["phone", "voice"], notify_targets: [], mobile_app_services: [], voice_targets: [],
  });
  panel._call = async () => ({
    succeeded_channels: ["phone"],
    failed_channels: ["voice"],
    errors: ["voice: assist_satellite.hall: unavailable"],
  });
  const host = { textContent: "", className: "" };
  const dialog = { _preferencesOwner: "owner", querySelector: () => host };
  await panel._testDelivery(dialog, "owner", "all");
  assert.match(host.textContent, /Succeeded: phone/);
  assert.match(host.textContent, /Failed: voice/);
  assert.match(host.textContent, /assist_satellite.hall: unavailable/);
  assert.equal(host.className, "test-result hint");
});

test("an edit sends only intentional schedule and recipient changes", async (t) => {
  const { panel, form, dialog, save } = makeSaveFixture();
  const original = { id: "1", user_id: "first", activation_type: "time" };
  const sent = [];
  panel._call = async (_action, data) => sent.push(data);
  panel._load = async () => {};
  form.elements.user_id = { value: "first", selectedOptions: [{ text: "First" }] };
  form.elements.expires_after_preset.value = "custom";
  form.elements.expires_after_minutes = { value: "2" };
  form._initialTimes = {
    date: "2026-12-01", time: "12:00", expires_after_preset: "custom", expires_after_minutes: "2",
  };
  await panel._saveReminder(dialog, form, original);
  assert.equal(sent.length, 1);
  for (const key of ["user_id", "due", "expires_after_seconds"]) assert.equal(key in sent[0], false);

  const prior = globalThis.confirm;
  t.after(() => { globalThis.confirm = prior; });
  form.elements.user_id = { value: "second", selectedOptions: [{ text: "Second" }] };
  form.elements.time.value = "12:10";
  form.elements.expires_after_minutes.value = "10";
  globalThis.confirm = () => false;
  await panel._saveReminder(dialog, form, original);
  assert.equal(sent.length, 1);
  assert.equal(dialog.closeCount, 1);
  assert.equal(save.disabled, false);
  globalThis.confirm = (text) => /history to Second/.test(text);
  await panel._saveReminder(dialog, form, original);
  assert.equal(sent[1].user_id, "second");
  assert.equal(sent[1].due, "2026-12-01T12:10:00");
  assert.equal(sent[1].expires_after_seconds, 600);
});

test("an unscheduled one-off can be renamed, but rescheduling needs both fields", async () => {
  const { panel, form, dialog } = makeSaveFixture();
  form._editingReminder = { id: "1", activation_type: "time", due: null };
  form.elements.date.value = "";
  form.elements.time.value = "";
  form._initialTimes = { date: "", time: "" };
  const sent = [];
  panel._call = async (_op, data) => sent.push(data);
  panel._load = async () => {};
  panel._syncTimeRequired(form);
  assert.equal(form.elements.date.required, false);
  assert.equal(form.elements.time.required, false);
  await panel._saveReminder(dialog, form, form._editingReminder);
  assert.equal("due" in sent[0], false);
  form.elements.date.value = "2026-12-19";
  panel._syncTimeRequired(form);
  assert.equal(form.elements.time.required, true);
  form.elements.time.value = "18:30";
  await panel._saveReminder(dialog, form, form._editingReminder);
  assert.equal(sent[1].due, "2026-12-19T18:30:00");
});

test("series comparison ignores property ordering and detects removing a limit", () => {
  const { panel, form } = makeSaveFixture();
  const recurrence = {
    anchor_local: "2026-12-01T12:00:42", frequency: "daily", interval: 1,
    timezone: "UTC", occurrence_count: 3, end_date: null,
  };
  form._editingReminder = { recurrence };
  Object.assign(form.elements, {
    frequency: { value: "daily" }, interval: { value: "1" }, timezone: { value: "UTC" },
    end_date: { value: "" }, occurrence_count: { value: "3" },
  });
  const selected = panel._recurrenceData(form);
  assert.equal(selected.first_reminder, recurrence.anchor_local);
  assert.equal(panel._recurrenceChanged({ ...selected, end_date: null }, recurrence), false);
  assert.equal(panel._recurrenceChanged({ ...selected, occurrence_count: null }, recurrence), true);
  form.elements.time.value = "12:01";
  assert.equal(panel._recurrenceChanged(panel._recurrenceData(form), recurrence), true);
});


test("a stale recurrence preview cannot overwrite a newer schedule or a closed form", async (t) => {
  const panel = new Panel();
  const timers = [];
  t.mock.method(globalThis, "setTimeout", (callback) => { timers.push(callback); return timers.length; });
  t.mock.method(globalThis, "clearTimeout", () => {});
  panel._hass = { locale: { language: "en-GB" } };
  const form = { isConnected: true };
  const renders = [];
  panel._updateBehaviorSummary = () => renders.push(form._schedulePreview.text);
  const responses = [];
  panel._call = (action, data) => {
    assert.equal(action, "preview_recurrence");
    assert.equal(data.limit, 1);
    return new Promise((resolve) => responses.push(resolve));
  };
  const rule = { timezone: "Europe/Dublin", frequency: "daily", interval: 1 };
  panel._nextOccurrenceSummary(form, rule);
  panel._nextOccurrenceSummary(form, { ...rule });
  assert.equal(timers.length, 1);
  const first = timers[0]();
  panel._nextOccurrenceSummary(form, { ...rule, interval: 2 });
  const second = timers[1]();
  responses[1]({ occurrences: ["2026-12-11T13:45:00Z"] });
  await second;
  responses[0]({ occurrences: ["2026-12-10T13:45:00Z"] });
  await first;
  assert.equal(renders.length, 1);
  assert.match(renders[0], /11 Dec 2026 at 13:45/);
  panel._nextOccurrenceSummary(form, rule);
  const final = timers[2]();
  panel._cancelSchedulePreview(form);
  responses[2]({ occurrences: [] });
  await final;
  assert.equal(renders.length, 1);
});


test("a late test result cannot appear under a different recipient", async () => {
  const panel = new Panel();
  panel._preferencesPayload = () => ({ channels: ["phone"] });
  const reply = Promise.withResolvers();
  panel._call = () => reply.promise;
  const host = { textContent: "", className: "" };
  const dialog = { _preferencesOwner: "first", querySelector: () => host };
  const pending = panel._testDelivery(dialog, "first", "phone");
  dialog._preferencesOwner = "second";
  host.textContent = "";
  reply.resolve({ succeeded_channels: ["phone"] });
  await pending;
  assert.equal(host.textContent, "");
});

test("reopening preferences while a previous save is pending isolates both saves", async () => {
  const panel = new Panel();
  panel._hass = { user: { id: "u" } };
  panel._preferencesPayload = () => ({ channels: ["phone"] });
  const calls = [];
  panel._call = () => { const reply = Promise.withResolvers(); calls.push(reply); return reply.promise; };
  const dialog = { _preferencesOwner: "u", _preferencesSession: Symbol(), querySelector: () => null };
  const first = panel._savePreferences(dialog, "u");
  dialog._preferencesSession = Symbol();
  const second = panel._savePreferences(dialog, "u");
  assert.equal(calls.length, 2);
  calls[0].resolve({ preferences: { name: "old" } });
  assert.equal(await first, false);
  assert.equal(await panel._savePreferences(dialog, "u"), false);
  assert.equal(calls.length, 2);
  calls[1].resolve({ preferences: { name: "current" } });
  assert.equal(await second, true);
  assert.equal(panel._preferences.name, "current");
});


test("a pending native save cannot change another form's transport or close its dialog", async () => {
  await import("../custom_components/reminders/frontend/reminders-panel-polish.js");
  const { panel, dialog, form } = makeSaveFixture();
  dialog.showModal = () => {};
  const calls = [];
  let finish;
  const delay = new Promise((resolve) => { finish = resolve; });
  panel._hass = { callWS: async (msg) => {
    calls.push(msg);
    if (calls.length === 1) await delay;
    return {};
  } };
  panel._load = async () => true;
  form._nativeRules = {
    activation: [], deliveryTriggers: [], deliveryConditions: [],
    completion: [{ trigger: "event", event_type: "private_completion" }],
  };
  form.elements.complete_when_enabled.checked = true;
  panel._showDialog(dialog);
  const first = panel._saveReminder(dialog, form, null);
  const next = makeSaveFixture();
  panel._showDialog(dialog);
  await panel._saveReminder(dialog, next.form, null);
  finish();
  await first;
  assert.deepEqual(calls.map((msg) => msg.type), ["reminders/create_native_scheduled", "reminders/create"]);
  assert.deepEqual(calls[0].completion_triggers, form._nativeRules.completion);
  assert.equal(calls[1].completion_triggers, undefined);
  assert.equal(dialog.closeCount, 1);
});


test("converting a one-time reminder preserves precision until the user edits its time or zone", () => {
  const { panel, form } = makeSaveFixture();
  panel._hass = { config: { time_zone: "Europe/Dublin" } };
  const due = "2026-07-01T11:00:43.123456+00:00";
  form._editingReminder = { due, activation_type: "time", recurring: false };
  Object.assign(form.elements, {
    date: { value: "2026-07-01" }, time: { value: "12:00" },
    frequency: { value: "daily" }, interval: { value: "1" },
    timezone: { value: "Europe/Dublin" }, end_date: { value: "" }, occurrence_count: { value: "" },
  });
  assert.equal(panel._recurrenceData(form).first_reminder, due);
  form.elements.timezone.value = "UTC";
  assert.equal(panel._recurrenceData(form).first_reminder, "2026-07-01T12:00:00");
  form.elements.timezone.value = "Europe/Dublin";
  form.elements.time.value = "12:01";
  assert.equal(panel._recurrenceData(form).first_reminder, "2026-07-01T12:01:00");
});

test("stopping a series preserves the exact instant in a repeated hour", async () => {
  const { panel, form, dialog } = makeSaveFixture();
  panel._hass = { config: { time_zone: "Europe/Dublin" } };
  const due = "2026-10-25T01:15:42.987654+00:00";
  const original = { id: "series", due, activation_type: "time", recurring: true };
  form._editingReminder = original;
  form.elements.date.value = "2026-10-25";
  form.elements.time.value = "01:15";
  const sent = [];
  panel._call = async (_op, data) => sent.push(data);
  panel._load = async () => {};
  await panel._saveReminder(dialog, form, original);
  assert.equal(sent[0].repeat_schedule, false);
  assert.equal(sent[0].due, due);
  form.elements.time.value = "02:15";
  await panel._saveReminder(dialog, form, original);
  assert.equal(sent[1].due, "2026-10-25T02:15:00");
});
