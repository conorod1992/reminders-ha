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
  define: (name, ctor) => registry.set(name, ctor),
  get: (name) => registry.get(name),
};
globalThis.Option = class {};
await import("../custom_components/reminders/frontend/reminders-panel-polish.js");
const Panel = registry.get("reminders-management-panel");

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function panelFixture() {
  const panel = new Panel();
  panel.isConnected = true;
  panel._hass = { user: { is_admin: false }, connection: { subscribeMessage: async () => () => {} } };
  panel._renderList = () => {};
  panel._showError = () => {};
  panel._clearError = () => {};
  panel._load = async () => true;
  panel._call = async () => ({ preferences: { configured: true } });
  return panel;
}

test("a transient first-start failure releases the guard and permits retry", async () => {
  const panel = panelFixture();
  panel._call = async () => { throw new Error("temporarily disconnected"); };
  await panel._start();
  assert.equal(panel._started, false);
  assert.equal(panel._startupInFlight, false);
  panel._call = async () => ({ preferences: { configured: true } });
  await panel._start();
  assert.equal(panel._started, true);
  assert.equal(panel._startupInFlight, false);
  panel.disconnectedCallback();
});

test("disconnect during preferences fetch cannot subscribe or open a dialog", async () => {
  const panel = panelFixture();
  const pending = deferred();
  let subscribed = 0;
  let opened = 0;
  panel._call = () => pending.promise;
  panel._hass.connection.subscribeMessage = async () => { subscribed++; return () => {}; };
  panel._openPreferences = () => { opened++; };
  const startup = panel._start();
  panel.isConnected = false;
  panel.disconnectedCallback();
  pending.resolve({ preferences: { configured: false } });
  await startup;
  assert.equal(subscribed, 0);
  assert.equal(opened, 0);
  assert.equal(panel._started, false);
  assert.equal(panel._startupInFlight, false);
});

test("late subscription is immediately released after disconnect", async () => {
  const panel = panelFixture();
  const pending = deferred();
  let unsubscribes = 0;
  const subscribed = deferred();
  panel._hass.connection.subscribeMessage = () => {
    subscribed.resolve();
    return pending.promise;
  };
  const startup = panel._start();
  // Wait until the subscription request has genuinely started.
  await subscribed.promise;
  panel.isConnected = false;
  panel.disconnectedCallback();
  pending.resolve(() => { unsubscribes++; });
  await startup;
  assert.equal(unsubscribes, 1);
  assert.equal(panel._unsubscribe, undefined);
  assert.equal(panel._started, false);
});

test("stale startup cannot replace the new connection on reconnect", async () => {
  const panel = panelFixture();
  const old = deferred();
  let calls = 0;
  panel._call = () => (++calls === 1 ? old.promise : Promise.resolve({ preferences: { configured: true } }));
  const first = panel._start();
  panel.isConnected = false;
  panel.disconnectedCallback();
  panel.isConnected = true;
  const second = panel._start();
  await second;
  old.resolve({ preferences: { configured: true } });
  await first;
  assert.equal(panel._started, true);
  assert.equal(panel._startupInFlight, false);
  assert.equal(panel._preferences.configured, true);
});


test("initial snapshot includes changes made while the subscription starts", async () => {
  const panel = panelFixture();
  let active = false;
  panel._hass.connection.subscribeMessage = async () => {
    active = true;
    return () => { active = false; };
  };
  panel._load = async () => { panel._items = active ? [{ id: "latest" }] : []; return true; };
  await panel._start();
  assert.deepEqual(panel._items, [{ id: "latest" }]);
  panel.disconnectedCallback();
  assert.equal(active, false);
});

test("a failed initial snapshot releases its subscription before retry", async () => {
  const panel = panelFixture();
  let active = 0;
  panel._hass.connection.subscribeMessage = async () => { active++; return () => { active--; }; };
  panel._load = async () => false;
  await panel._start();
  assert.equal(active, 0);
  assert.equal(panel._started, false);
  panel._load = async () => true;
  await panel._start();
  assert.equal(active, 1);
  panel.disconnectedCallback();
  assert.equal(active, 0);
});

test("switching accounts retires old data, callbacks and administrator scope", async () => {
  const panel = panelFixture();
  let releases = 0, oldChanged, loads = 0;
  panel._hass.user = { id: "admin", is_admin: true };
  panel._hass.connection.subscribeMessage = async (cb) => {
    oldChanged = cb;
    return () => { releases++; };
  };
  panel._call = async (command) => command === "users"
    ? { users: [{ id: "private" }] } : { preferences: { configured: true } };
  panel._load = async () => { loads++; return true; };
  panel._renderShell = () => {};
  await panel._start();
  panel._scope = "user";
  panel._selectedUser = "private";
  panel._items = panel._history = [{ id: "private" }];
  panel._linkedReminder = { id: "private" };
  panel._query = "private";
  const ready = deferred();
  panel.hass = {
    user: { id: "ordinary", is_admin: false },
    connection: { subscribeMessage: async () => { ready.resolve(); return () => { releases++; }; } },
  };
  assert.equal(releases, 1);
  assert.deepEqual(panel._items, []);
  assert.deepEqual(panel._history, []);
  assert.deepEqual(panel._users, []);
  assert.equal(panel._linkedReminder, null);
  assert.equal(panel._query, "");
  assert.equal(panel._scope, "mine");
  assert.equal(panel._selectedUser, "");
  await ready.promise;
  await new Promise((resolve) => setImmediate(resolve));
  oldChanged();
  assert.equal(loads, 2);
  panel.disconnectedCallback();
  assert.equal(releases, 2);
});

test("first-run preferences cannot replace an open reminder draft", async () => {
  const panel = panelFixture();
  let opened = 0;
  const dialog = { open: true, addEventListener() {} };
  panel.shadowRoot.querySelector = (selector) => selector === "#dialog" ? dialog : null;
  panel._call = async () => ({ preferences: { configured: false } });
  panel._openPreferences = () => { opened++; };
  await panel._start();
  assert.equal(opened, 0);
  panel.disconnectedCallback();
});


test("losing the signed-in user retires private data before another session starts", async () => {
  const panel = panelFixture();
  let stops = 0, requests = 0;
  panel._renderShell = () => {};
  panel._hass.user = { id: "original", is_admin: true };
  panel._hass.connection.subscribeMessage = async () => () => { stops++; };
  panel._call = async (command) => {
    requests++;
    return command === "users" ? { users: [{ id: "private" }] } : { preferences: { configured: true } };
  };
  await panel._start();
  const prior = requests;
  panel._items = panel._history = [{ id: "private" }];
  panel._scope = "all";
  panel.hass = null;
  assert.equal(stops, 1);
  assert.deepEqual(panel._items, []);
  assert.deepEqual(panel._history, []);
  assert.deepEqual(panel._users, []);
  assert.equal(panel._scope, "mine");
  assert.equal(panel._preferences, null);
  panel.hass = { user: null };
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(requests, prior);
  const started = deferred();
  panel.hass = {
    user: { id: "next", is_admin: false },
    connection: { subscribeMessage: async () => { started.resolve(); return () => { stops++; }; } },
  };
  await started.promise;
  assert.equal(requests, prior + 1);
  panel.disconnectedCallback();
});

test("replacing a connection for the same owner retires its live subscription", async () => {
  const panel = panelFixture();
  let stops = 0, starts = 0;
  panel._renderShell = () => {};
  const user = { id: "same", is_admin: false };
  const connection = () => ({ subscribeMessage: async () => { starts++; return () => { stops++; }; } });
  panel._hass = { user, connection: connection() };
  await panel._start();
  panel.hass = { ...panel._hass, states: {} };
  assert.equal(starts, 1);
  const next = connection();
  panel.hass = { user, connection: next };
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(stops, 1);
  assert.equal(starts, 2);
  panel.hass = { user, connection: next };
  assert.equal(stops, 1);
  panel.disconnectedCallback();
  assert.equal(stops, 2);
});
