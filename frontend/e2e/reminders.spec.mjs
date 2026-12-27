import { test, expect } from "@playwright/test";

// This suite uses a *real* authenticated Home Assistant instance. It is not
// mocked: it runs in PR CI against a disposable installation, or manually with an existing
// authorized test session.
const configured = Boolean(process.env.HA_URL && process.env.HA_STORAGE_STATE);
test.skip(!configured, "Set HA_URL and HA_STORAGE_STATE (see README) first.");

async function openReminders(page) {
  await page.goto("/reminders");
  const panel = page.locator("reminders-management-panel");
  await expect(panel).toBeVisible();
  await expect(panel.locator("h1")).toHaveText("Reminders");
  await expect(panel.locator("#list .loading")).toHaveCount(0);
  return panel;
}

test("authenticated panel loads, switches views and keeps the search usable", async ({ page }) => {
  const panel = await openReminders(page);
  await panel.getByRole("tab", { name: "All reminders" }).click();
  await expect(panel.getByRole("tab", { name: "All reminders" })).toHaveAttribute("aria-selected", "true");
  await panel.getByRole("tab", { name: "History" }).click();
  await expect(panel.getByRole("tab", { name: "History" })).toHaveAttribute("aria-selected", "true");
  const search = panel.locator('input[type="search"]');
  await search.fill("test-not-present-" + Date.now());
  await expect(search).toHaveValue(/test-not-present-/);
  await panel.getByRole("tab", { name: "Upcoming" }).click();
  await expect(panel.locator("#error")).toBeEmpty();
});

test("form cancellation protects unsaved work and restores focus", async ({ page }) => {
  const panel = await openReminders(page);
  const add = panel.getByRole("button", { name: /add reminder/i });
  await add.click();
  const dialog = panel.locator("dialog");
  await expect(dialog).toBeVisible();
  await dialog.locator('[name="title"]').fill("PR4 unsaved test");
  page.once("dialog", async (confirm) => {
    expect(confirm.type()).toBe("confirm");
    await confirm.dismiss();
  });
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeVisible();
  page.once("dialog", async (confirm) => confirm.accept());
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).not.toBeVisible();
  await expect(add).toBeFocused();
});

test("notification deep-link rejects non-existent reminder without leaking a card", async ({ page }) => {
  await page.goto("/reminders?reminder_id=pr4-nonexistent-identifier");
  const panel = page.locator("reminders-management-panel");
  await expect(panel).toBeVisible();
  await expect(panel.locator("#list .loading")).toHaveCount(0);
  await expect(panel.locator("#error")).toBeEmpty();
  await expect(panel.getByText("Opened from notification")).toHaveCount(0);
});

// Mutation tests require explicit opt-in. They create and then delete an
// identifiable disposable reminder; never enable against production by default.
test("create, find and delete a disposable reminder through the real UI", async ({ page }) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1", "Mutation tests require HA_E2E_MUTATE=1.");
  const panel = await openReminders(page);
  const title = "PR4 E2E " + Date.now();
  await panel.getByRole("button", { name: /add reminder/i }).click();
  const dialog = panel.locator("dialog");
  await dialog.locator('[name="title"]').fill(title);
  // Use the visible Tomorrow shortcut rather than browser-local date values.
  await dialog.locator('[data-quick="tomorrow"]').click();
  await dialog.locator('button[type="submit"]').click();
  await expect(dialog).not.toBeVisible();
  await panel.getByRole("tab", { name: "All reminders" }).click();
  await panel.locator('input[type="search"]').fill(title);
  // The card is already visible before the debounced search runs. Exercise
  // the filtered result, whose render replaces the earlier action menu.
  await expect.poll(() => panel.evaluate(
    (element) => element._loading ? null : element._query,
  )).toBe(title);
  const card = panel.locator(".card", { hasText: title });
  await expect(card).toBeVisible();
  await card.locator("summary[aria-label='More actions']").click();
  await expect(card.getByRole("button", { name: "Delete" })).toBeVisible();
  await panel.evaluate((element) => element._load());
  await card.getByRole("button", { name: "Delete" }).click();
  const confirm = panel.locator("dialog");
  await confirm.getByRole("button", { name: "Delete" }).click();
  await expect(card).toHaveCount(0);
});

test("non-admin can open the editor without administrator-only mobile services", async ({ browser }) => {
  test.skip(!process.env.HA_NONADMIN_STORAGE_STATE,
    "Provide HA_NONADMIN_STORAGE_STATE to test actual non-admin permissions.");
  const context = await browser.newContext({
    storageState: process.env.HA_NONADMIN_STORAGE_STATE,
  });
  try {
    const page = await context.newPage();
    const panel = await openReminders(page);
    await panel.getByRole("button", { name: /add reminder/i }).click();
    const dialog = panel.locator("dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.locator(".mobile-app-label")).toBeHidden();
    await dialog.getByRole("button", { name: "Cancel" }).click();
  } finally {
    await context.close();
  }
});

test("non-admin cannot view a different user's reminder via deep link", async ({ browser }) => {
  test.skip(!process.env.HA_NONADMIN_STORAGE_STATE || !process.env.HA_OTHER_USER_REMINDER_ID,
    "Provide separate-account state and a disposable other-user reminder ID.");
  const context = await browser.newContext({
    storageState: process.env.HA_NONADMIN_STORAGE_STATE,
  });
  try {
    const page = await context.newPage();
    await page.goto("/reminders?reminder_id=" +
      encodeURIComponent(process.env.HA_OTHER_USER_REMINDER_ID));
    const panel = page.locator("reminders-management-panel");
    await expect(panel).toBeVisible();
    await expect(panel.locator("#list .loading")).toHaveCount(0);
    await expect(panel.locator("#error")).toBeEmpty();
    await expect(panel.getByText("Opened from notification")).toHaveCount(0);
    await expect(panel.getByText("Private administrator sentinel")).toHaveCount(0);
  } finally {
    await context.close();
  }
});


test("keyboard tab focus survives an asynchronous data refresh", async ({ page }) => {
  const panel = await openReminders(page);
  const upcoming = panel.getByRole("tab", { name: "Upcoming" });
  await upcoming.focus();
  await upcoming.press("ArrowRight");
  await expect(panel.getByRole("tab", { name: "All reminders" })).toBeFocused();
  await panel.evaluate(async (element) => { await element._load(); });
  await expect(panel.getByRole("tab", { name: "All reminders" })).toBeFocused();
});

test("renaming a classic reminder preserves its delivery condition", async ({page}) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1", "Requires disposable test mutations");
  const panel = await openReminders(page);
  const title = "Classic editor regression " + Date.now();
  const reminder = await panel.evaluate(async (element, title) => {
    const result = await element._hass.callWS({type:"reminders/create", title, due:new Date(Date.now()+86400000).toISOString(), deliver_when:{type:"state",entity_id:"input_boolean.review_ready",to:"on"}});
    return result.reminder;
  }, title);
  try {
    await panel.evaluate(async (element) => { await element._load(); });
    await panel.evaluate((element, reminder) => element._openReminderForm(reminder), reminder);
    const dialog = panel.locator("dialog");
    await dialog.locator('[name="title"]').fill(title + " renamed");
    await dialog.locator('button[type="submit"]').click();
    await expect(dialog).not.toBeVisible();
    const saved = await panel.evaluate(async (element,id) => (await element._hass.callWS({type:"reminders/get",reminder_id:id})).reminder,reminder.id);
    expect(saved.deliver_when).toEqual(reminder.deliver_when);
    expect(saved.delivery_triggers).toEqual([]);
  } finally {
    await panel.evaluate(async (element,id) => element._hass.callWS({type:"reminders/delete",reminder_id:id}),reminder.id);
  }
});

const callReminder = (panel, op, args = {}) => panel.evaluate(
  (element, msg) => element._hass.callWS(msg), { type: "reminders/" + op, ...args },
);

async function rename(panel, original) {
  await panel.evaluate((element, record) => element._openReminderForm(record), original);
  const dialog = panel.locator("dialog");
  await dialog.locator('[name="title"]').fill(original.title + " renamed");
  await dialog.locator('button[type="submit"]').click();
  await expect(dialog).not.toBeVisible();
  const saved = (await callReminder(panel, "get", { reminder_id: original.id })).reminder;
  expect(saved.title).toBe(original.title + " renamed");
  expect(saved.current_occurrence_id).toBe(original.current_occurrence_id);
  expect(saved.due).toBe(original.due);
  expect(saved.status).toBe(original.status);
  return saved;
}

test.describe("edits preserve unrelated reminder state", () => {
  test.skip(process.env.HA_E2E_MUTATE !== "1", "Requires disposable test mutations");

  test("a native rename sends the three rule lists in one scheduled update", async ({ page }) => {
    const panel = await openReminders(page);
    const { reminder } = await callReminder(panel, "create_native_scheduled", {
      title: "Native rules", due: new Date(Date.now() + 86400000).toISOString(),
      delivery_triggers: [{ trigger: "event", event_type: "reminders_test_wait" }],
      delivery_conditions: [{ condition: "state", entity_id: "input_boolean.review_ready", state: "on" }],
      completion_triggers: [{ trigger: "event", event_type: "reminders_test_done" }],
    });
    try {
      await panel.evaluate((element) => {
        const call = element._call.bind(element);
        element.mutations = [];
        element._call = (action, data) => {
          if (["update", "set_native_rules", "update_native_scheduled"].includes(action)) element.mutations.push(action);
          return call(action, data);
        };
      });
      const saved = await rename(panel, reminder);
      expect(await panel.evaluate((element) => element.mutations)).toEqual(["update_native_scheduled"]);
      for (const key of ["delivery_triggers", "delivery_conditions", "completion_triggers"]) {
        expect(saved[key]).toHaveLength(1);
        expect(saved[key]).toEqual(reminder[key]);
      }
    } finally { await callReminder(panel, "delete", { reminder_id: reminder.id }); }
  });

  test("a delayed skip response cannot close a new draft", async ({ page }) => {
    const panel = await openReminders(page);
    const { reminder } = await callReminder(panel, "create_recurring", {
      title: "Skip while editing", frequency: "daily", interval: 1, timezone: "Europe/Dublin",
      first_reminder: new Date(Date.now() + 2 * 86400000).toISOString().slice(0, 10) + "T09:30:00",
      occurrence_count: 3,
    });
    const target = { reminder_id: reminder.id };
    try {
      await panel.evaluate((element, record) => {
        const call = element._call.bind(element);
        const hold = Promise.withResolvers();
        const done = Promise.withResolvers();
        element._call = async (action, payload) => {
          const result = await call(action, payload);
          if (action === "skip_next") {
            done.resolve();
            await hold.promise;
          }
          return result;
        };
        element.waitForSkip = () => done.promise;
        element.releaseSkip = () => hold.resolve();
        element._confirmSkip(record);
      }, reminder);
      const dialog = panel.locator("dialog");
      await dialog.locator(".confirm").click();
      await expect(dialog.locator(".confirm")).toBeDisabled();
      await panel.evaluate((element) => element.waitForSkip());
      await dialog.locator(".cancel").click();
      await panel.getByRole("button", { name: /add reminder/i }).click();
      await dialog.locator('[name="title"]').fill("Keep this draft");
      await panel.evaluate((element) => element.releaseSkip());
      const saved = (await callReminder(panel, "get", target)).reminder;
      expect(saved.occurrence_history.filter((row) => row.status === "skipped")).toHaveLength(1);
      await expect(dialog).toBeVisible();
      await expect(dialog.locator('[name="title"]')).toHaveValue("Keep this draft");
    } finally { await callReminder(panel, "delete", target); }
  });

  test("a rename keeps a completed occurrence complete", async ({ page }) => {
    const panel = await openReminders(page);
    const due = new Date(Date.now() - 180000);
    due.setUTCSeconds(54, 0);
    const { reminder } = await callReminder(panel, "create", {
      title: "Completed example", due: due.toISOString(), allow_manual_completion: true,
      delivery_mode: "custom", channels: ["persistent_notification"],
    });
    const target = { reminder_id: reminder.id };
    try {
      await callReminder(panel, "complete", target);
      const before = (await callReminder(panel, "get", target)).reminder;
      expect(before.status).toBe("completed");
      const saved = await rename(panel, before);
      expect(saved.occurrence_history).toEqual(before.occurrence_history);
    } finally { await callReminder(panel, "delete", target); }
  });

  test("a rename keeps the skip on a count-limited series", async ({ page }) => {
    const panel = await openReminders(page);
    const date = new Date(Date.now() + 2 * 86400000).toISOString().slice(0, 10);
    const { reminder } = await callReminder(panel, "create_recurring", {
      title: "Limited series", first_reminder: date + "T09:00:42", frequency: "daily",
      interval: 1, timezone: "Europe/Dublin", occurrence_count: 3,
    });
    const target = { reminder_id: reminder.id };
    try {
      await callReminder(panel, "skip_next", target);
      const before = (await callReminder(panel, "get", target)).reminder;
      expect(before.due).not.toBe(reminder.due);
      await panel.evaluate((element, record) => element._openReminderForm(record), before);
      const dialog = panel.locator("dialog");
      const summary = dialog.locator(".behavior-summary");
      const exact = (value) => panel.evaluate((element, due) => {
        const day = new Intl.DateTimeFormat(element._hass.locale?.language, {
          timeZone: "Europe/Dublin", dateStyle: "medium",
        }).format(new Date(due));
        return `${day} at 09:00:42 (Europe/Dublin)`;
      }, value);
      await expect(summary).toContainText(await exact(before.due));
      await dialog.locator('[name="interval"]').evaluate((input) => {
        input.value = "2";
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await expect(summary).toContainText(await exact(reminder.due));
      await dialog.evaluate((host) => host.close());
      const saved = await rename(panel, before);
      expect(saved.recurrence).toEqual(before.recurrence);
    } finally { await callReminder(panel, "delete", target); }
  });

  test("a missing recipient in the administrator list cannot cause a transfer", async ({ page }) => {
    const panel = await openReminders(page);
    const { reminder } = await callReminder(panel, "create", {
      title: "Owner missing from the list", due: new Date(Date.now() + 86400000).toISOString(),
    });
    const target = { reminder_id: reminder.id };
    try {
      // Simulate the cached list before a new account arrived. No HA accounts are changed.
      await panel.evaluate((element) => { element._users = [{ id: "different", name: "Another user" }]; });
      const saved = await rename(panel, reminder);
      expect(saved.user_id).toBe(reminder.user_id);
    } finally { await callReminder(panel, "delete", target); }
  });
});

test("relative shortcut refreshes the summary and sends the later instance of a repeated hour", async ({ page }) => {
  const panel = await openReminders(page);
  await page.clock.setFixedTime(new Date("2026-10-25T00:55:00Z"));
  const result = await panel.evaluate(async (element) => {
    // Keep this clock-controlled check entirely local to the form.
    element._hass = { ...element._hass, config: { ...element._hass.config, time_zone: "Europe/Dublin" } };
    const due = [];
    element._call = async (_op, payload) => { due.push(payload.due); };
    element._load = async () => {};
    const dialog = element.shadowRoot.querySelector("dialog");
    for (const manual of [false, true]) {
      element._openReminderForm();
      const form = dialog.querySelector("form");
      form.elements.title.value = "Repeated hour";
      form.querySelector('[data-quick="10m"]').click();
      if (manual) {
        form.elements.time.value = "02:15";
        form.elements.time.dispatchEvent(new Event("input", { bubbles: true }));
      }
      due.push(form.querySelector(".behavior-summary").textContent);
      await element._saveReminder(dialog, form, null);
    }
    return due;
  });
  expect(result[0]).toContain("01:05");
  expect(result[1]).toBe("2026-10-25T01:05:00.000Z");
  expect(result[2]).toContain("02:15");
  expect(result[3]).toBe("2026-10-25T02:15:00");
});

test.describe("disposable preferences", () => {
  test.skip(process.env.HA_E2E_MUTATE !== "1" || process.env.HA_E2E_DISPOSABLE !== "1"
    || process.env.HA_URL !== "http://localhost:8123", "Requires a disposable HA profile");

  const restore = async (panel, { default_delivery_policy, ...settings }) =>
    callReminder(panel, "set_preferences", { ...default_delivery_policy, ...settings });

  test("saving preferences preserves quiet channels and warns before pruning", async ({ page }) => {
    const panel = await openReminders(page);
    const original = (await callReminder(panel, "get_preferences")).preferences;
    try {
      const { preferences } = await callReminder(panel, "set_preferences", {
        channels: ["persistent_notification"], quiet_hours_enabled: true, quiet_hours_hold: true,
        quiet_hours_channels: ["phone", "voice"], quiet_hours_fallback_channels: [],
      });
      await panel.evaluate((element) => element._openPreferences(false));
      const dialog = panel.locator("dialog");
      await expect(dialog.locator('[name="quiet_hold"]')).toBeChecked();
      await expect(dialog.locator(".quiet-summary")).toContainText("phone, voice");
      await expect(dialog.locator(".quiet-summary")).toContainText("Fallback: none");
      await dialog.locator(".save").click();
      await expect(dialog).not.toBeVisible();
      expect((await callReminder(panel, "get_preferences")).preferences).toEqual(preferences);

      await panel.evaluate((element) => element._openPreferences(false));
      await dialog.locator("details summary").click();
      await dialog.locator('[name="retention_days"]').fill("1");
      page.once("dialog", async (confirm) => {
        expect(confirm.message()).toMatch(/permanently remove/);
        await confirm.dismiss();
      });
      await dialog.locator(".save").click();
      await expect(dialog).toBeVisible();
      await dialog.locator(".cancel").click();
      await expect(dialog).not.toBeVisible();
      expect((await callReminder(panel, "get_preferences")).preferences).toEqual(preferences);
    } finally { await restore(panel, original); }
  });

  test("removing finished one-time reminders requires explicit confirmation", async ({ page }) => {
    const panel = await openReminders(page);
    const original = (await callReminder(panel, "get_preferences")).preferences;
    try {
      await callReminder(panel, "set_preferences", { remove_finished_one_time: false });
      await panel.evaluate((element) => element._openPreferences(false));
      const dialog = panel.locator("dialog");
      await dialog.locator("details summary").click();
      const remove = dialog.locator('[name="remove_finished"]');
      await expect(remove).not.toBeChecked();
      await remove.check();
      page.once("dialog", async (prompt) => {
        expect(prompt.message()).toMatch(/permanently remove finished one-time reminders/);
        await prompt.dismiss();
      });
      await dialog.locator(".save").click();
      await expect(dialog).toBeVisible();
      expect((await callReminder(panel, "get_preferences")).preferences.remove_finished_one_time).toBe(false);
      page.once("dialog", (prompt) => prompt.accept());
      await dialog.locator(".save").click();
      await expect(dialog).not.toBeVisible();
      expect((await callReminder(panel, "get_preferences")).preferences).toEqual({ ...original, remove_finished_one_time: true });
    } finally { await restore(panel, original); }
  });

  test("Use defaults ignores draft edits and keeps a failed save open for retry", async ({ page }) => {
    const panel = await openReminders(page);
    const original = (await callReminder(panel, "get_preferences")).preferences;
    try {
      const { preferences } = await callReminder(panel, "set_preferences", {
        channels: ["persistent_notification"], configured: false,
      });
      await panel.evaluate(async (element) => {
        await element._openPreferences(true);
        const call = element._call.bind(element);
        element._call = async (op, payload) => {
          if (op === "set_preferences") {
            element._call = call;
            throw new Error("Test save failed");
          }
          return call(op, payload);
        };
      });
      const dialog = panel.locator("dialog");
      await dialog.locator("details summary").click();
      await dialog.locator('[name="retention_days"]').fill("1");
      await dialog.locator('.channels input[value="phone"]').check();
      const defaults = dialog.getByRole("button", { name: "Use defaults" });
      await defaults.click();
      await expect(dialog).toBeVisible();
      await expect(dialog.locator(".test-result")).toContainText("Test save failed");
      await defaults.click();
      await expect(dialog).not.toBeVisible();
      const saved = (await callReminder(panel, "get_preferences")).preferences;
      expect(saved).toEqual({ ...preferences, configured: true });
    } finally { await restore(panel, original); }
  });
});

test("real element disconnect invalidates a late response and cleans up subscriptions", async ({ page }) => {
  const panel = await openReminders(page);
  const observed = await panel.evaluate(async (live) => {
    const child = document.createElement(live.localName);
    const preferences = (await live._hass.callWS({ type: "reminders/get_preferences" })).preferences;
    let requests = 0, subscriptions = 0, released = 0;
    const delayed = Promise.withResolvers();
    const subscribed = Promise.withResolvers();
    const firstStarted = Promise.withResolvers();
    const hass = {
      ...live._hass, user: { ...live._hass.user, is_admin: false },
      callWS: async (msg) => {
        if (msg.type === "reminders/get_preferences") {
          if (++requests === 1) {
            firstStarted.resolve();
            return delayed.promise;
          }
          return { preferences: { ...preferences, history_retention_days: 90, configured: true } };
        }
        return { reminders: [], total: 0 };
      },
      connection: {
        subscribeMessage: async () => {
          subscriptions++;
          subscribed.resolve();
          return () => { released++; };
        },
      },
    };
    child.hass = hass;
    document.body.append(child);
    await firstStarted.promise;
    child.remove();
    document.body.append(child);
    delayed.resolve({ preferences: { ...preferences, history_retention_days: 77, configured: true } });
    await subscribed.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
    const days = child._preferences?.history_retention_days;
    child.hass = hass;
    child.remove();
    await new Promise((resolve) => setTimeout(resolve, 0));
    return { requests, subscriptions, released, days };
  });
  expect(observed).toEqual({ requests: 2, subscriptions: 1, released: 1, days: 90 });
});


test("switching tabs during a search sends the typed query on the first request", async ({ page }) => {
  const panel = await openReminders(page);
  const query = await panel.evaluate((element) => {
    const root = element.shadowRoot;
    const search = root.querySelector('input[type="search"]');
    const original = element._call.bind(element);
    const received = Promise.withResolvers();
    element._call = (action, data) => {
      if (action === "history") {
        element._call = original;
        received.resolve(data.query ?? null);
      }
      return original(action, data);
    };
    search.value = "current search";
    search.dispatchEvent(new Event("input"));
    root.querySelector('[data-view="history"]').click();
    return received.promise;
  });
  expect(query).toBe("current search");
  await expect(panel.locator('input[type="search"]')).toHaveValue("current search");
});

test.describe("account changes in a disposable panel", () => {
  test.skip(process.env.HA_E2E_DISPOSABLE !== "1" || !process.env.HA_OTHER_USER_REMINDER_ID,
    "Requires both disposable users.");

  test("a failed scope change clears the old cards until a successful retry", async ({ page }) => {
    const panel = await openReminders(page);
    const sentinel = panel.getByText("Private administrator sentinel");
    await expect(sentinel).toBeVisible();
    await panel.evaluate((element) => {
      const original = element._call.bind(element);
      element._call = (action, data) => {
        if (action === "list" && data.scope === "user") {
          element._call = original;
          return Promise.reject(new Error("Test scope change failed"));
        }
        return original(action, data);
      };
    });
    await panel.locator(".scope select").first().selectOption("user");
    await expect(panel.locator("#error")).toContainText("Test scope change failed");
    await expect(sentinel).toHaveCount(0);
    await panel.getByRole("button", { name: "Try again" }).click();
    await expect(panel.locator("#list .loading")).toHaveCount(0);
    await expect(panel.locator("#error")).toBeEmpty();
    await panel.locator(".scope select").first().selectOption("mine");
    await expect(sentinel).toBeVisible();
  });

  test("changing preferences owner drops an earlier delivery result and hides stale fields", async ({ page }) => {
    const panel = await openReminders(page);
    await panel.evaluate(async (element) => {
      await element._openPreferences(false);
      const original = element._call.bind(element);
      const delivery = Promise.withResolvers();
      const preferences = Promise.withResolvers();
      element._call = (action, data) => {
        if (action === "test_delivery") return delivery.promise;
        if (action === "get_preferences") return preferences.promise.then(() => original(action, data));
        return original(action, data);
      };
      element.finishTest = () => delivery.resolve({ succeeded_channels: ["phone"] });
      element.finishPreferences = () => preferences.resolve();
    });
    const dialog = panel.locator("dialog");
    await dialog.getByRole("button", { name: "Test phone" }).click();
    await expect(dialog.locator(".test-result")).toContainText("Sending test");
    await dialog.locator("#preference-user select").selectOption({ label: "Review ordinary user" });
    await expect(dialog.locator(".channels")).not.toBeVisible();
    await expect(dialog.locator(".save")).toBeDisabled();
    await panel.evaluate((element) => element.finishPreferences());
    await expect(dialog.locator(".save")).toBeEnabled();
    await panel.evaluate((element) => element.finishTest());
    await expect(dialog.locator(".test-result")).toBeEmpty();
    await expect(dialog.locator(".channels")).toBeVisible();
    await dialog.locator(".cancel").click();
  });
});

test("restore a snoozed date and switch between one time and daily without losing rules", async ({ page }) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1" || process.env.HA_E2E_DISPOSABLE !== "1", "Disposable server only");
  const panel = await openReminders(page);
  const due = new Date(Date.now() + 2 * 86400000);
  due.setUTCHours(13, 17, 43, 123);
  const { reminder } = await callReminder(panel, "create_native_scheduled", {
    title: "Convert " + Date.now(), due: due.toISOString(),
    delivery_triggers: [{ trigger: "event", event_type: "reminders_test_wait" }],
    delivery_conditions: [], completion_triggers: [],
  });
  const target = { reminder_id: reminder.id };
  try {
    await callReminder(panel, "snooze", { ...target, duration_seconds: 900 });
    await panel.evaluate((element) => element._load());
    const card = panel.locator(".card", { hasText: reminder.title });
    const restore = card.getByRole("button", { name: "Restore original time" });
    await expect(restore).toBeVisible();
    await restore.click();
    await expect.poll(async () => (await callReminder(panel, "get", target)).reminder.due).toBe(reminder.due);
    let current = (await callReminder(panel, "get", target)).reminder;
    for (const repeat of [true, false]) {
      await panel.evaluate((element, record) => element._openReminderForm(record), current);
      const dialog = panel.locator("dialog");
      if (current.recurring) {
        const activation = dialog.locator('[name="activation_type"]');
        await activation.selectOption("trigger");
        await activation.selectOption("time");
        await expect(dialog.locator('[name="repeat"]')).toBeChecked();
      }
      await dialog.locator('[name="repeat"]').setChecked(repeat);
      await dialog.locator('button[type="submit"]').click();
      await expect(dialog).not.toBeVisible();
      current = (await callReminder(panel, "get", target)).reminder;
      expect(current.recurring).toBe(repeat);
      expect(current.delivery_triggers).toEqual(reminder.delivery_triggers);
      expect(Date.parse(current.due)).toBe(due.getTime());
    }
  } finally { await callReminder(panel, "delete", target); }
});

test("an open panel keeps receiving changes across live integration reloads", async ({ page }) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1" || process.env.HA_E2E_DISPOSABLE !== "1", "Disposable server only");
  const panel = await openReminders(page);
  const title = "Live edits " + Date.now();
  const { reminder } = await callReminder(panel, "create", {
    title, due: new Date(Date.now() + 86400000).toISOString(),
  });
  const target = { reminder_id: reminder.id };
  try {
    await expect(panel.getByText(title, { exact: true })).toBeVisible();
    for (const i of [1, 2]) {
      await panel.evaluate(async (element) => {
        const hass = element._hass;
        const path = "config/config_entries/entry";
        const entries = await hass.callApi("GET", path);
        const installed = entries.filter(entry => entry.domain === "reminders");
        if (installed.length !== 1) throw new Error("Missing test integration");
        await hass.callApi("POST", path + "/" + installed[0].entry_id + "/reload");
      });
      const edited = title + " after reload " + i;
      await callReminder(panel, "update", { ...target, title: edited });
      await expect(panel.getByText(edited, { exact: true })).toBeVisible();
      // A second mutation cannot be satisfied by a refresh queued during setup.
      await callReminder(panel, "update", { ...target, title });
      await expect(panel.getByText(title, { exact: true })).toBeVisible();
    }
  } finally { await callReminder(panel, "delete", target); }
});

test("missing notification destinations fail in a delivery test and in history", async ({ page }) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1" || process.env.HA_E2E_DISPOSABLE !== "1", "Disposable server only");
  const panel = await openReminders(page);
  const channel = {
    channels: ["phone", "voice"], notify_targets: ["notify.reminders_missing"],
    mobile_app_services: ["notify.mobile_app_reminders_missing"], voice_targets: ["assist_satellite.reminders_missing"],
  };
  const result = await callReminder(panel, "test_delivery", channel);
  expect(result.succeeded_channels).toEqual([]);
  expect(result.failed_channels).toEqual(["phone", "voice"]);
  expect(result.errors).toHaveLength(3);
  const { reminder } = await callReminder(panel, "create", {
    ...channel, title: "Test missing targets " + Date.now(),
    due: new Date(Date.now() - 60000).toISOString(), delivery_mode: "custom",
  });
  const target = { reminder_id: reminder.id };
  try {
    const { reminder: saved } = await callReminder(panel, "get", target);
    expect(saved.status).toBe("failed");
    const row = saved.occurrence_history.at(-1);
    expect(row.succeeded_channels).toEqual([]);
    expect(row.failed_channels).toEqual(["phone", "voice"]);
    expect(row.delivery_errors).toEqual(result.errors);
    expect(row.delivered_at).toBeNull();
  } finally { await callReminder(panel, "delete", target); }
});

test("one disabled-by-default household sensor follows changes and reloads without content", async ({ page }) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1" || process.env.HA_E2E_DISPOSABLE !== "1"
    || process.env.HA_URL !== "http://localhost:8123", "Disposable server only");
  const panel = await openReminders(page);
  const registry = () => panel.evaluate(async (element) =>
    (await element._hass.callWS({ type: "config/entity_registry/list" }))
      .filter(item => item.platform === "reminders" && item.entity_id.startsWith("sensor.")));
  const entries = await registry();
  expect(entries).toHaveLength(1);
  expect(entries[0].disabled_by).toBe("integration");
  const id = entries[0].entity_id;
  const enable = (enabled) => panel.evaluate((element, data) =>
    element._hass.callWS({ type: "config/entity_registry/update", ...data }),
    { entity_id: id, disabled_by: enabled ? null : "user" });
  const reload = () => panel.evaluate(async (element) => {
    const path = "config/config_entries/entry";
    const entry = (await element._hass.callApi("GET", path)).find(item => item.domain === "reminders");
    await element._hass.callApi("POST", path + "/" + entry.entry_id + "/reload");
  });
  const sensor = () => panel.evaluate((element, key) =>
    element._hass.callApi("GET", "states/" + key), id);
  const created = [];
  try {
    await enable(true);
    await reload();
    const before = await sensor();
    expect(typeof before.attributes.attention_count).toBe("number");
    const title = "Private sensor example " + Date.now();
    const due = new Date(Date.now() + 300000).toISOString();
    const add = async (when) => {
      const { reminder } = await callReminder(panel, "create", {
        title, due: when, acknowledgement_policy: "required",
        delivery_mode: "custom", channels: ["persistent_notification"],
      });
      created.push({ reminder_id: reminder.id });
    };
    await add(due);
    await add(new Date(Date.now() - 60000).toISOString());
    for (const refresh of [false, true]) {
      if (refresh) await reload();
      const state = await sensor();
      expect(state.attributes.attention_count).toBe(before.attributes.attention_count + 1);
      expect(Math.abs(Date.parse(state.state) - Date.parse(due))).toBeLessThan(1000);
      expect(JSON.stringify(state)).not.toContain(title);
      for (const item of created) expect(JSON.stringify(state)).not.toContain(item.reminder_id);
      expect((await registry()).map(item => item.entity_id)).toEqual([id]);
    }
    await callReminder(panel, "acknowledge", created[1]);
    expect((await sensor()).attributes.attention_count).toBe(before.attributes.attention_count);
  } finally {
    for (const target of created) await callReminder(panel, "delete", target);
    await enable(false);
    await reload();
  }
});

test("snoozing a delivered daily alert shows both dates and preserves the next occurrence", async ({ page }) => {
  test.skip(process.env.HA_E2E_MUTATE !== "1" || process.env.HA_E2E_DISPOSABLE !== "1", "Disposable server only");
  const panel = await openReminders(page);
  const title = "Two dates " + Date.now();
  const { reminder } = await callReminder(panel, "create_recurring", {
    title, frequency: "daily", interval: 1, timezone: "UTC", occurrence_count: 3,
    first_reminder: new Date(Date.now() + 4000).toISOString().slice(0, 19),
    allow_manual_completion: true, acknowledgement_policy: "not_required", delivery_mode: "custom", channels: ["persistent_notification"],
  });
  const target = { reminder_id: reminder.id };
  const read = async () => (await callReminder(panel, "get", target)).reminder;
  try {
    await expect.poll(async () => (await read()).occurrence_history[0].status, { timeout: 15000 }).toBe("delivered");
    const regular = await read();
    const card = panel.locator("article.card", { hasText: title });
    await card.getByRole("button", { name: "Snooze", exact: true }).click();
    await panel.locator("dialog").getByRole("button", { name: "10 minutes" }).click();
    await expect(card).toContainText("Snoozed until");
    const saved = await read();
    const retry = saved.occurrence_history[0];
    expect(retry.status).toBe("scheduled");
    expect(retry.snoozed).toBe(true);
    expect(saved.due).toBe(regular.due);
    expect(saved.current_occurrence_id).toBe(regular.current_occurrence_id);
    const format = (date) => panel.evaluate((element, value) => element._formatDate(value), date);
    await expect(card.locator(".when")).toContainText(await format(retry.due));
    await expect(card).toContainText("Next regular reminder " + await format(regular.due));
    await expect(card.getByRole("button", { name: "Done now" })).toHaveCount(0);
    await card.getByRole("button", { name: "Done", exact: true }).click();
    await expect.poll(async () => (await read()).occurrence_history[0].status).toBe("completed");
    expect((await read()).current_occurrence_id).toBe(regular.current_occurrence_id);
    await expect(card).not.toContainText("Snoozed until");
  } finally { await callReminder(panel, "delete", target); }
});
