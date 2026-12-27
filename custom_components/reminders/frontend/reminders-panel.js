import {
  WEEKDAYS,
  acknowledgementSummary,
  currentCompletableOccurrence,
  outstandingOccurrences,
  deliverySummary,
  historyDeliverySummary,
  historyHighlights,
  localDateTime,
  quickTimeParts,
  relativeQuickDue,
  recurrenceSummary,
  suggestedStates,
  triggerRepeatSummary,
  upcomingDue,
  upcomingSection,
  relativeTime,
  reminderNextStep,
  scheduledInstantSummary,
  scheduledLocalSummary,
  zonedInputParts,
} from "./reminders-utils.js";

const CHANNELS = [
  ["persistent_notification", "Home Assistant notification (generic alert)"],
  ["phone", "Phone notification"],
  ["voice", "Voice announcement"],
];

class RemindersManagementPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._items = [];
    this._history = [];
    this._users = [];
    this._view = "upcoming";
    this._scope = "mine";
    this._selectedUser = "";
    this._query = "";
    this._loading = true;
    this._started = false;
    this._preferences = null;
    this._linkedReminderId = new URLSearchParams(globalThis.location?.search || "").get("reminder_id");
    this._linkedReminder = null;
  }

  set hass(value) {
    const previous = this._panelOwner || this._hass?.user;
    const switched = previous && (
      !value?.user || previous.id !== value.user.id || previous.is_admin !== value.user.is_admin
    );
    const reconnected = previous && this._hass?.connection !== value?.connection;
    if (switched || reconnected) this._stopPanel({ keepDialog: !switched });
    if (switched) {
      this._items = [];
      this._history = [];
      this._users = [];
      this._scope = "mine";
      this._selectedUser = this._query = "";
      this._preferences = this._linkedReminder = null;
      this._historyTotal = this._listTotal = 0;
      this._loadedFilterKey = this._filtersKey = undefined;
      this._lastListAnnouncement = undefined;
    }
    if (switched || !this._panelOwner) {
      this._panelOwner = value?.user && { id: value.user.id, is_admin: value.user.is_admin };
    }
    this._hass = value;
    if (switched && this.isConnected) this._renderShell();
    for (const picker of this.shadowRoot?.querySelectorAll("ha-entity-picker") || []) picker.hass = value;
    if (value?.user && this.isConnected && !this._started) this._start();
  }
  get hass() { return this._hass; }
  set narrow(value) { this.toggleAttribute("narrow", Boolean(value)); }
  set panel(value) { this._panel = value; }
  set route(value) { this._route = value; }

  connectedCallback() {
    this._renderShell();
    if (this._hass?.user && !this._started) this._start();
  }

  disconnectedCallback() {
    this._stopPanel();
  }

  _stopPanel({ keepDialog = false } = {}) {
    // The browser captures lifecycle callbacks when the element is defined.
    // Delegate so the startup module can retire its in-flight work as well.
    this._disconnectStartup?.();
    clearTimeout(this._searchTimer);
    this._searchTimer = undefined;
    this._openMenuIds = undefined;
    if (!keepDialog) {
      this._pendingActions = undefined;
      const dialog = this.shadowRoot?.querySelector?.("#dialog");
      this._cancelSchedulePreview(dialog?.querySelector?.("form"));
      if (dialog) {
        dialog._session = dialog._preferencesSession = dialog._deliveryTest = undefined;
      }
    }
    if (this._unsubscribe) this._unsubscribe();
    this._unsubscribe = undefined;
    this._started = false;
    this._loading = true;
  }

  async _start() {
    this._started = true;
    try {
      if (this._hass.user?.is_admin) this._users = (await this._call("users")).users;
      this._preferences = (await this._call("get_preferences")).preferences;
      await this._load();
      this._unsubscribe = await this._hass.connection.subscribeMessage(
        () => this._load(),
        { type: "reminders/subscribe" },
      );
      if (!this._preferences.configured) this._openPreferences(true);
    } catch (error) {
      this._showError(error);
    }
  }

  _call(command, data = {}) {
    return this._hass.callWS({ type: `reminders/${command}`, ...data });
  }

  async _load() {
    this._loading = true;
    this._renderList();
    try {
      const data = { scope: this._scope, query: this._query || undefined };
      if (this._scope === "user") data.user_id = this._selectedUser;
      if (this._view === "history") {
        data.limit = 100;
        const result = await this._call("history", data);
        this._history = result.history;
      } else {
        data.view = this._view;
        const result = await this._call("list", data);
        this._items = result.reminders;
      }
      this._clearError();
    } catch (error) {
      this._showError(error);
    } finally {
      this._loading = false;
      this._renderFilters();
      this._renderList();
    }
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host{display:block;min-height:100%;background:var(--primary-background-color);color:var(--primary-text-color);font-family:var(--paper-font-body1_-_font-family,Roboto,sans-serif)}
        *{box-sizing:border-box}.page{max-width:1080px;margin:auto;padding:24px}.top,.toolbar,.actions,.quick,.dialog-actions,.checkrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.top h1{margin:0 auto 0 0;font-size:28px}
        button{border:0;border-radius:8px;padding:10px 15px;background:var(--primary-color);color:var(--text-primary-color,#fff);font:inherit;cursor:pointer}button.secondary,.actions button,.quick button{background:transparent;color:var(--primary-color);border:1px solid var(--divider-color)}button.danger{color:var(--error-color);background:transparent;border:1px solid var(--error-color)}button:disabled{opacity:.55;cursor:wait}
        .filters{display:grid;gap:12px;margin:22px 0 16px}.tabs{display:flex;border-bottom:1px solid var(--divider-color);overflow:auto}.tab{border:0;border-radius:0;background:transparent;color:var(--secondary-text-color);padding:12px}.tab.active{color:var(--primary-color);border-bottom:3px solid var(--primary-color)}.toolbar input{flex:1;min-width:220px}.scope{display:flex;gap:8px;align-items:center}
        select,input,textarea{font:inherit;color:var(--primary-text-color);background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:7px;padding:10px;width:100%}select[multiple]{min-height:100px}label{display:grid;gap:6px;color:var(--secondary-text-color)}textarea{min-height:76px;resize:vertical}.fieldrow{display:grid;grid-template-columns:1fr 1fr;gap:12px}.checkrow label{display:flex;align-items:center;gap:6px;color:var(--primary-text-color)}input[type=checkbox],input[type=radio]{width:auto}.picker-host,.picker-host ha-entity-picker,.picker-host select{display:block;width:100%}
        .list{display:grid;gap:12px}.date-heading{margin:18px 2px 2px;font-size:18px}.card{display:grid;grid-template-columns:165px 1fr auto;gap:18px;align-items:center;padding:18px;background:var(--card-background-color);border-radius:12px;box-shadow:var(--ha-card-box-shadow,0 2px 4px rgba(0,0,0,.12))}.when{font-weight:500}.when .relative{display:block;margin-top:4px;color:var(--secondary-text-color);font-size:13px;font-weight:400}.name{font-size:18px;font-weight:500}.meta,.message,.hint{margin-top:5px;color:var(--secondary-text-color);line-height:1.4}.actions{justify-content:flex-end}.actions button{padding:7px 10px}.status{display:inline-block;border-radius:999px;padding:3px 8px;background:var(--secondary-background-color);font-size:12px;text-transform:capitalize}.status.awaiting_acknowledgement{color:var(--warning-color)}.status.failed{color:var(--error-color)}.status.paused{color:var(--warning-color)}.next-step{margin-top:9px;font-size:13px;line-height:1.4;color:var(--primary-text-color);border-left:3px solid var(--warning-color);padding-left:10px}.linked-reminder-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:8px}.outstanding-occurrences{margin-top:12px;padding-top:8px;border-top:1px solid var(--divider-color)}.outstanding-row{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-top:8px}.outstanding-row .actions{justify-content:flex-start}
        .overflow{position:relative}.overflow>summary{list-style:none;margin:0;padding:7px 12px;border:1px solid var(--divider-color);border-radius:8px;color:var(--primary-color);font-size:20px;line-height:1;cursor:pointer}.overflow>summary::-webkit-details-marker{display:none}.overflow-menu{position:absolute;right:0;z-index:2;min-width:170px;display:grid;padding:6px;background:var(--card-background-color);border-radius:9px;box-shadow:0 5px 20px rgba(0,0,0,.3)}.overflow-menu button{border:0;text-align:left;color:var(--primary-text-color);background:transparent}.overflow-menu button.danger{color:var(--error-color)}.behavior-summary{padding:14px;border-radius:9px;background:var(--secondary-background-color)}.behavior-summary strong{display:block;margin-bottom:6px}.behavior-summary ul{margin:0;padding-left:20px}.expiry-custom.hidden{display:none}
        .sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
        .empty,.loading{padding:48px 16px;text-align:center;color:var(--secondary-text-color)}.error{display:none;padding:12px 16px;margin:16px 0;border-left:4px solid var(--error-color);background:var(--card-background-color)}.error.show{display:block}.form-error{padding:12px 16px;border-left:4px solid var(--error-color);background:var(--secondary-background-color);color:var(--primary-text-color)}.success{color:var(--success-color);padding:8px 0}
        dialog{width:min(680px,calc(100vw - 24px));max-height:calc(100vh - 32px);overflow:auto;border:0;border-radius:12px;padding:0;background:var(--card-background-color);color:var(--primary-text-color);box-shadow:0 8px 28px rgba(0,0,0,.35)}dialog::backdrop{background:rgba(0,0,0,.45)}.dialog{padding:22px}.dialog h2{margin:0 0 8px}.form{display:grid;gap:16px}.dialog-actions{justify-content:flex-end;margin-top:20px}.hidden{display:none!important}details{border-top:1px solid var(--divider-color);padding-top:12px}summary{cursor:pointer;color:var(--primary-color);margin-bottom:14px}.advanced{display:grid;gap:16px}.quick button.selected{background:var(--primary-color);color:#fff}.preview{padding:10px;border-radius:8px;background:var(--secondary-background-color)}
        .activation-panel,#recurrence{display:grid;gap:14px}.repeat-toggle{margin-top:2px}.notes textarea{min-height:64px}.advanced{gap:10px}.option-group{border:1px solid var(--divider-color);border-radius:9px;padding:0}.option-group>summary{display:grid;gap:2px;padding:12px 14px;margin:0;color:var(--primary-text-color);font-weight:500}.option-group>summary .hint{margin:0;font-size:12px;font-weight:400}.option-content{display:grid;gap:16px;padding:4px 14px 14px}.option-content h3,.context-editor h3{font-size:15px;margin:4px 0 0}.trigger-fields,.context-trigger-fields,.context-editor{display:grid;gap:12px}.expert-note{padding:9px 10px;border-radius:7px;background:var(--secondary-background-color);color:var(--secondary-text-color);font-size:13px}.hint{font-size:13px}
        :is(button,input,select,textarea,summary):focus-visible{outline:3px solid var(--primary-color);outline-offset:3px}
        @media(max-width:420px){.page{padding:12px}.dialog{padding:14px}.top{align-items:stretch}.top h1{width:100%}.top button{flex:1 1 auto}.dialog-actions button{flex:1 1 100%}.card{padding:12px}.actions button{min-height:40px}}
        @media(max-width:720px){.page{padding:16px}.card{grid-template-columns:1fr;gap:8px}.actions{justify-content:flex-start;border-top:1px solid var(--divider-color);padding-top:8px}.fieldrow{grid-template-columns:1fr}.toolbar,.scope{width:100%}.scope select{flex:1}}
        .preferences-pending{display:none!important}
      </style>
      <main class="page">
        <div class="top"><h1>Reminders</h1><button id="prefs" class="secondary">Preferences</button><button id="add">+ Add reminder</button></div>
        <div id="error" class="error" role="alert"></div>
        <div id="filters" class="filters"></div>
        <div id="list-status" class="sr-only" role="status" aria-live="polite"></div>
        <section id="list" class="list"></section>
      </main><dialog id="dialog"></dialog>`;
    this.shadowRoot.querySelector("#add").onclick = () => this._openReminderForm();
    this.shadowRoot.querySelector("#prefs").onclick = () => this._openPreferences(false);
    this._renderFilters();
    this._renderList();
  }

  _renderFilters() {
    const host = this.shadowRoot?.querySelector("#filters");
    if (!host) return;
    // Reminder updates and debounced searches should not replace a focused
    // search control; rebuilding it loses focus, caret and the user's typing.
    const filterKey = [
      this._view, this._scope, this._selectedUser,
      Boolean(this._hass?.user?.is_admin),
    ].join("|");
    if (host.childElementCount && this._filtersKey === filterKey) {
      const existingSearch = host.querySelector('input[type="search"]');
      if (existingSearch && !this._searchTimer && this.shadowRoot.activeElement !== existingSearch) {
        existingSearch.value = this._query;
      }
      return;
    }
    this._filtersKey = filterKey;
    host.replaceChildren();
    const tabs = document.createElement("div");
    tabs.className = "tabs";
    for (const [view, label] of [["upcoming", "Upcoming"], ["triggered", "Triggered"], ["recurring", "Recurring"], ["expired", "Expired"], ["history", "History"], ["failed", "Failed"]]) {
      const button = document.createElement("button");
      button.className = `tab${view === this._view ? " active" : ""}`;
      button.textContent = label;
      button.onclick = () => { this._view = view; this._load(); };
      tabs.append(button);
    }
    const toolbar = document.createElement("div");
    toolbar.className = "toolbar";
    const search = document.createElement("input");
    search.type = "search";
    search.placeholder = this._view === "history" ? "Search history" : "Search title or message";
    search.value = this._query;
    search.oninput = () => {
      clearTimeout(this._searchTimer);
      this._query = search.value.trim();
      this._searchTimer = setTimeout(() => {
        this._searchTimer = undefined;
        this._load();
      }, 250);
    };
    toolbar.append(search);
    if (this._hass?.user?.is_admin) toolbar.append(this._scopeControls());
    host.append(tabs, toolbar);
  }

  _scopeControls() {
    const wrap = document.createElement("div");
    wrap.className = "scope";
    const select = document.createElement("select");
    for (const [value, text] of [["mine", "My reminders"], ["all", "All users"], ["user", "Specific user"]]) {
      select.add(new Option(text, value, false, value === this._scope));
    }
    select.onchange = () => {
      this._scope = select.value;
      if (this._scope === "user" && !this._selectedUser) this._selectedUser = this._users[0]?.id || "";
      this._load();
    };
    wrap.append(select);
    if (this._scope === "user") {
      const users = this._userSelect(this._selectedUser);
      users.onchange = () => { this._selectedUser = users.value; this._load(); };
      wrap.append(users);
    }
    return wrap;
  }

  _renderList() {
    const host = this.shadowRoot?.querySelector("#list");
    if (!host) return;
    const menus = host.querySelectorAll?.("details.overflow");
    if (menus?.length) {
      this._openMenuIds = new Set([...menus].filter((menu) => menu.open).map((menu) => menu._reminderId));
    }
    host.replaceChildren();
    if (this._loading) { host.innerHTML = '<div class="loading">Loading...</div>'; return; }
    if (this._pageFailed) {
      if (this._started) host.append(this._action("Try again", () => this._load(), "secondary"));
      return;
    }
    const values = this._view === "history" ? this._history : this._items;
    if (this._linkedReminder) {
      const heading = document.createElement("div");
      heading.className = "linked-reminder-heading";
      const title = document.createElement("strong");
      title.textContent = "Opened from notification";
      const close = this._action("Close", () => {
        this._linkedReminder = null;
        this._linkedReminderId = null;
        this._renderList();
      }, "secondary");
      heading.append(title, close);
      host.append(heading, this._reminderCard(this._linkedReminder));
    }
    if (!values.length) {
      if (this._linkedReminder) return;
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.innerHTML = `<p>${this._query ? "No matching reminders" : this._view === "history" ? "No reminder history yet" : this._view === "attention" ? "Nothing needs your attention" : "No reminders here"}</p>`;
      host.append(empty);
      return;
    }
    if (this._view === "upcoming") {
      const groups = new Map([
        ["Awaiting dismissal", []], ["Action available", []],
        ["Waiting for conditions", []], ["Overdue", []],
        ["Today", []], ["Tomorrow", []], ["This week", []], ["Later", []],
      ]);
      const ungrouped = [];
      for (const item of values) {
        if (this._linkedReminder?.id === item.id) continue;
        const section = upcomingSection(item, this._hass.config.time_zone);
        if (section && groups.has(section)) groups.get(section).push(item);
        else ungrouped.push(item);
      }
      for (const [label, items] of groups) {
        if (!items.length) continue;
        const heading = document.createElement("h2"); heading.className = "date-heading"; heading.textContent = label; host.append(heading);
        for (const item of items) host.append(this._reminderCard(item));
      }
      for (const item of ungrouped) host.append(this._reminderCard(item));
      return;
    }
    for (const item of values) {
      if (this._view !== "history" && item.id === this._linkedReminder?.id) continue;
      host.append(this._view === "history" ? this._historyCard(item) : this._reminderCard(item));
    }
  }

  _reminderCard(reminder) {
    const card = document.createElement("article");
    card.className = "card";
    const when = document.createElement("div");
    when.className = "when";
    const due = upcomingDue(reminder);
    when.textContent = reminder.activation_type === "trigger"
      ? (reminder.trigger_summary || "Waiting for trigger")
      : reminder.paused ? "Series paused"
        : reminder.status === "waiting_for_context"
          ? `Due ${this._formatDate(reminder.scheduled_due || reminder.due)}`
          : this._formatDate(due);
    if (reminder.activation_type === "time" && due && !reminder.paused
        && ["pending", "waiting_for_trigger", "inactive_before_available_from"].includes(reminder.status)) {
      const relative = document.createElement("span"); relative.className = "relative"; relative.textContent = relativeTime(due, this._hass.locale?.language); when.append(relative);
    }
    const body = document.createElement("div");
    const title = document.createElement("div");
    title.className = "name";
    title.textContent = reminder.title;
    body.append(title);
    if (reminder.message) {
      const message = document.createElement("div");
      message.className = "message";
      message.textContent = reminder.message;
      body.append(message);
    }
    const meta = document.createElement("div");
    meta.className = "meta";
    const displayStatus = reminder.status === "acknowledged" ? "dismissed" : reminder.status === "awaiting_acknowledgement" ? "awaiting dismissal" : reminder.status.replaceAll("_", " ");
    const values = reminder.activation_type === "trigger"
      ? [displayStatus, triggerRepeatSummary(reminder), reminder.cooldown_seconds ? `At least ${this._duration(reminder.cooldown_seconds)} between reminders` : null, reminder.complete_when_summary ? `Automatically completes ${reminder.complete_when_summary.toLowerCase()}` : null, reminder.escalation ? `Keeps reminding after ${reminder.escalation.initial_delay_minutes} min until handled` : null, deliverySummary(reminder, reminder.user_id === this._hass?.user?.id ? this._preferences : null), acknowledgementSummary(reminder, reminder.user_id === this._hass?.user?.id ? this._preferences : null)].filter(Boolean)
      : [recurrenceSummary(reminder, this._hass.locale?.language), reminder.deliver_when_summary ? `After the scheduled time, ${reminder.deliver_when_summary.toLowerCase()}` : null, reminder.complete_when_summary ? `Automatically completes ${reminder.complete_when_summary.toLowerCase()}` : null, reminder.escalation ? `Keeps reminding after ${reminder.escalation.initial_delay_minutes} min until handled` : null, deliverySummary(reminder, reminder.user_id === this._hass?.user?.id ? this._preferences : null), acknowledgementSummary(reminder, reminder.user_id === this._hass?.user?.id ? this._preferences : null)].filter(Boolean);
    if (reminder.next_snooze_due) {
      values.push("Snoozed until " + this._formatDate(reminder.next_snooze_due));
      if (reminder.status === "pending" && reminder.recurring && reminder.due && due !== reminder.due) {
        values.push("Next regular reminder " + this._formatDate(reminder.due));
      }
    }
    if (reminder.delivery_errors?.length) values.push(`Delivery issues: ${reminder.delivery_errors.join(", ")}`);
    if (reminder.owner_name) values.push(reminder.owner_name);
    if (reminder.managed_externally && reminder.source) values.push(`Managed by ${reminder.source}`);
    meta.textContent = values.join(" · ");
    body.append(meta);
    const nextStep = reminderNextStep(reminder, (value) => this._formatDate(value));
    if (nextStep) {
      const explanation = document.createElement("div");
      explanation.className = "next-step";
      explanation.textContent = nextStep;
      body.append(explanation);
    }
    const actions = document.createElement("div");
    actions.className = "actions";
    const outstanding = outstandingOccurrences(reminder);
    const single = outstanding.length === 1 ? outstanding[0] : null;
    const retrying = ["scheduled", "delivering"].includes(single?.status);
    const upcomingTask = currentCompletableOccurrence(reminder);
    if (upcomingTask) {
      actions.append(this._action("Done now", () => this._complete(reminder, upcomingTask.id)));
    }
    // Generic "Done" and "Dismiss" must never silently select one of several
    // unresolved recurring occurrences. Show each occurrence with its own date.
    if (single && reminder.allow_manual_completion) {
      actions.append(this._action("Done", () => this._complete(reminder, single.id)));
    }
    if (single && !retrying && !single.external_action_id) {
      for (const item of reminder.external_actions || []) {
        actions.append(this._action(item.label, () => this._externalAction(reminder, single.id, item.id)));
      }
    }
    if (outstanding.length > 1) {
      body.append(this._outstandingDetails(reminder, outstanding));
    }
    if (reminder.status === "failed" && reminder.activation_type === "time"
        && !reminder.recurring && !reminder.managed_externally && !reminder.paused) {
      actions.append(this._action("Retry now", () => this._retryFailed(reminder)));
    }
    const current = reminder.occurrence_history?.find((item) => item.id === reminder.current_occurrence_id);
    const alreadySnoozed = retrying
      || (!single && reminder.recurring && reminder.next_snooze_due && !current?.snoozed);
    if (!reminder.paused && !alreadySnoozed && outstanding.length < 2) {
      actions.append(this._action("Snooze", () => this._openSnooze(reminder, single?.id)));
    }
    if (!reminder.paused && current?.snoozed && current.status === "scheduled" && reminder.activation_type === "time") {
      actions.append(this._action("Restore original time", () => this._runAction("update", {
        reminder_id: reminder.id, restore_schedule: true,
      })));
    }
    if (single?.status === "awaiting_acknowledgement") {
      actions.append(this._action("Dismiss", () => this._acknowledge(reminder, single.id)));
    }
    const overflow = document.createElement("details"); overflow.className = "overflow"; overflow.innerHTML = '<summary aria-label="More actions">⋮</summary><div class="overflow-menu"></div>';
    overflow._reminderId = reminder.id;
    overflow.open = Boolean(this._openMenuIds?.has(reminder.id));
    const menu = overflow.querySelector(".overflow-menu");
    if (!reminder.managed_externally) menu.append(this._action("Edit", () => this._openReminderForm(reminder)));
    menu.append(this._action("Duplicate", () => this._openReminderForm(null, reminder)));
    if (reminder.recurring && (reminder.due || reminder.paused) && !reminder.managed_externally) {
      menu.append(this._action(reminder.paused ? "Resume series" : "Pause series", () => this._runAction(reminder.paused ? "resume" : "pause", { reminder_id: reminder.id })));
      if (!reminder.paused) menu.append(this._action("Skip next", () => this._confirmSkip(reminder)));
    }
    menu.append(this._action("Delete", () => this._confirmDelete(reminder), "danger"));
    actions.append(overflow);
    card.append(when, body, actions);
    return card;
  }

  _outstandingDetails(reminder, occurrences) {
    const details = document.createElement("details");
    details.className = "outstanding-occurrences";
    const heading = document.createElement("summary");
    heading.textContent = `${occurrences.length} outstanding occurrences`;
    details.append(heading);
    for (const occurrence of occurrences.slice(0, 5)) {
      const row = document.createElement("div");
      row.className = "outstanding-row";
      const when = document.createElement("span");
      when.textContent = this._formatDate(occurrence.scheduled_due || occurrence.due);
      const actions = document.createElement("div");
      actions.className = "actions";
      const retrying = ["scheduled", "delivering"].includes(occurrence.status);
      if (!retrying) {
        actions.append(this._action("Snooze", () => this._openSnooze(reminder, occurrence.id)));
      }
      if (reminder.allow_manual_completion) {
        actions.append(this._action("Done", () => this._complete(reminder, occurrence.id)));
      }
      if (occurrence.status === "awaiting_acknowledgement") {
        actions.append(this._action("Dismiss", () => this._acknowledge(reminder, occurrence.id)));
      }
      if (!retrying && !occurrence.external_action_id) {
        for (const item of reminder.external_actions || []) {
          actions.append(this._action(item.label, () => this._externalAction(reminder, occurrence.id, item.id)));
        }
      }
      row.append(when, actions);
      details.append(row);
    }
    if (occurrences.length > 5) {
      const more = document.createElement("div");
      more.className = "hint";
      more.textContent = "Older occurrences can be managed in History.";
      const button = this._action("View History", () => {
        this._view = "history";
        this._load();
      }, "secondary");
      details.append(more, button);
    }
    return details;
  }

  _historyCard(row) {
    const occurrence = row.occurrence;
    const card = document.createElement("article");
    card.className = "card";
    const when = document.createElement("div");
    when.className = "when";
    when.textContent = this._formatDate(occurrence.scheduled_due);
    const body = document.createElement("div");
    const title = document.createElement("div");
    title.className = "name";
    title.textContent = row.title;
    const status = document.createElement("span");
    status.className = `status ${occurrence.status}`;
    status.textContent = occurrence.status === "acknowledged" ? "dismissed" : occurrence.status === "awaiting_acknowledgement" ? "awaiting dismissal" : occurrence.status.replaceAll("_", " ");
    const details = document.createElement("div");
    details.className = "meta";
    const channelText = historyDeliverySummary(occurrence);
    const extras = [channelText];
    if (occurrence.failed_channels.length) extras.push(`Failed: ${occurrence.failed_channels.join(", ")}`);
    if (occurrence.suppressed_channels.length) extras.push(`Quiet hours suppressed: ${occurrence.suppressed_channels.join(", ")}`);
    if (occurrence.snoozed) extras.push("Snoozed");
    extras.push(...historyHighlights(occurrence, (value) => this._formatDate(value)));
    if (row.owner_name) extras.push(row.owner_name);
    details.textContent = extras.join(" · ");
    body.append(title, status, details);
    const actions = document.createElement("div");
    actions.className = "actions";
    if (["delivered", "awaiting_acknowledgement"].includes(occurrence.status)) {
      actions.append(this._action("Snooze", () => this._openSnooze({ id: row.reminder_id, title: row.title, recurring: row.recurring }, occurrence.id)));
      if (!occurrence.external_action_id) for (const item of row.external_actions || []) {
        actions.append(this._action(item.label, () => this._externalAction({ id: row.reminder_id }, occurrence.id, item.id)));
      }
    }
    if (row.allow_manual_completion && ["delivered", "awaiting_acknowledgement"].includes(occurrence.status)) {
      actions.append(this._action("Done", () => this._complete({ id: row.reminder_id }, occurrence.id)));
    }
    if (occurrence.status === "awaiting_acknowledgement") actions.append(this._action("Dismiss", () => this._acknowledge({ id: row.reminder_id }, occurrence.id)));
    card.append(when, body, actions);
    return card;
  }

  _action(label, handler, className = "") {
    const button = document.createElement("button");
    button.textContent = label;
    button.className = className;
    button.onclick = handler;
    return button;
  }

  _contextTriggerEditor(prefix, label) {
    return `<div class="${prefix}-config context-editor hidden" data-context-prefix="${prefix}">
      <h3>${label}</h3>
      <label>Condition type<select name="${prefix}_trigger_type"><optgroup label="Common"><option value="state">Entity changes state</option><option value="numeric_state">Numeric value enters a range</option><option value="zone">Enter or leave a zone</option></optgroup><optgroup label="Advanced"><option value="event">Home Assistant event (advanced)</option><option value="named">Named trigger (advanced)</option></optgroup></select></label>
      <div class="context-trigger-fields ${prefix}-state-fields"><span class="hint">Match when an entity changes from or to a particular state.</span><label>Entity<span class="picker-host" data-picker="${prefix}_state_entity"></span><input name="${prefix}_state_entity" type="hidden"></label><div class="fieldrow"><label>Previous state (optional)<input name="${prefix}_state_from" maxlength="255"></label><label>New state (optional)<input name="${prefix}_state_to" maxlength="255"></label></div><label>Attribute (advanced, optional)<input name="${prefix}_state_attribute" maxlength="255"></label></div>
      <div class="context-trigger-fields ${prefix}-numeric-fields hidden"><span class="hint">Match when a sensor value crosses the threshold you set.</span><label>Entity<span class="picker-host" data-picker="${prefix}_numeric_entity"></span><input name="${prefix}_numeric_entity" type="hidden"></label><div class="fieldrow"><label>Above<input name="${prefix}_numeric_above" type="number" step="any"></label><label>Below<input name="${prefix}_numeric_below" type="number" step="any"></label></div><label>Attribute (advanced, optional)<input name="${prefix}_numeric_attribute" maxlength="255"></label></div>
      <div class="context-trigger-fields ${prefix}-zone-fields hidden"><label>Person or tracker<span class="picker-host" data-picker="${prefix}_zone_entity"></span><input name="${prefix}_zone_entity" type="hidden"></label><label>Zone<span class="picker-host" data-picker="${prefix}_zone_zone"></span><input name="${prefix}_zone_zone" type="hidden"></label><label>Event<select name="${prefix}_zone_event"><option value="enter">Enters</option><option value="leave">Leaves</option></select></label></div>
      <div class="context-trigger-fields ${prefix}-event-fields hidden"><div class="expert-note">Advanced: use this only when you know the Home Assistant event name and data.</div><label>Event type<input name="${prefix}_event_type" maxlength="128"></label><label>Event data (advanced, optional JSON object)<textarea name="${prefix}_event_data" placeholder='{"type":"printing_started"}'></textarea></label></div>
      <div class="context-trigger-fields ${prefix}-named-fields hidden"><div class="expert-note">Advanced: named triggers are intended for another integration or context engine.</div><label>Trigger ID<input name="${prefix}_trigger_id" maxlength="128" pattern="[a-z0-9][a-z0-9_.-]*"></label></div>
      <label class="${prefix}-duration-option">Must remain matching for (seconds)<input name="${prefix}_for_seconds" type="number" min="0" max="31536000" value="0"></label>
    </div>`;
  }

  _openReminderForm(reminder = null, duplicate = null) {
    const source = reminder || duplicate;
    const recurring = Boolean(source?.recurring);
    const triggered = source?.activation_type === "trigger";
    const rule = source?.recurrence;
    const zone = rule?.timezone || this._hass.config.time_zone;
    const dueParts = rule
      ? { date: rule.anchor_local.slice(0, 10), time: rule.anchor_local.slice(11, 16) }
      : duplicate || (reminder && !reminder.due)
        ? { date: "", time: "" }
        : zonedInputParts(source?.due, zone);
    const dialog = this.shadowRoot.querySelector("#dialog");
    dialog.innerHTML = `<div class="dialog"><h2>${reminder ? "Edit reminder" : duplicate ? "Duplicate reminder" : "Add reminder"}</h2>
      ${duplicate && !recurring ? '<p class="hint">Choose a new time before saving this copy.</p>' : ""}
      <form id="reminder-form" class="form">
        <label>Title<input name="title" required maxlength="255"></label>
        <label>Remind me<select name="activation_type"><option value="time">At a date and time</option><option value="trigger">When something happens</option></select></label>
        <div id="time-activation" class="activation-panel">
          <div class="quick" ${reminder || recurring ? "hidden" : ""}><button type="button" data-quick="10m">10 minutes</button><button type="button" data-quick="30m">30 minutes</button><button type="button" data-quick="1h">1 hour</button><button type="button" data-quick="later">Later today</button><button type="button" data-quick="tomorrow">Tomorrow morning</button></div>
          <div class="fieldrow"><label>Date<input name="date" type="date" required></label><label>Time<input name="time" type="time" required></label></div>
          ${reminder?.paused ? "" : '<label class="repeat-toggle"><span><input name="repeat" type="checkbox"> Repeat this reminder</span></label>'}
          <div id="recurrence" class="hidden">
            <div class="fieldrow"><label>Repeat<select name="frequency"><option value="daily">Daily</option><option value="weekly">Weekly</option><option value="monthly">Monthly</option><option value="yearly">Yearly</option></select></label><label>Every<input name="interval" type="number" min="1" value="1"></label></div>
            <div id="weekly" class="hidden"><span>Days</span><div class="checkrow weekdays"></div><div class="quick"><button type="button" data-days="weekday">Weekdays</button><button type="button" data-days="weekend">Weekends</button></div></div>
            <div id="monthly" class="hidden"><label>Monthly pattern<select name="monthly_mode"><option value="day_of_month">Day of month</option><option value="nth_weekday">Nth weekday</option><option value="last_weekday">Last weekday</option><option value="last_day">Last calendar day</option></select></label><div class="fieldrow monthly-pattern"><label class="day-field">Day<input name="day_of_month" type="number" min="1" max="31"></label><label class="week-field hidden">Which<input name="monthly_week" type="number" min="1" max="5"></label><label class="weekday-field hidden">Weekday<select name="monthly_weekday">${WEEKDAYS.map((day) => `<option value="${day}">${this._capitalize(day)}</option>`).join("")}</select></label></div></div>
            <div class="fieldrow"><label>End date (optional)<input name="end_date" type="date"></label><label>Stop after (optional)<input name="occurrence_count" type="number" min="1" placeholder="occurrences"></label></div>
            <label>Timezone<input name="timezone"></label><button type="button" class="secondary preview-button">Preview next dates</button><div class="preview hidden"></div>
          </div>
        </div>
        <div id="trigger-activation" class="activation-panel hidden">
          <label>Trigger type<select name="trigger_type"><optgroup label="Common triggers"><option value="state">Entity changes state</option><option value="numeric_state">Numeric value enters a range</option><option value="zone">Enter or leave a zone</option></optgroup><optgroup label="Advanced / expert"><option value="event">Home Assistant event (advanced)</option><option value="named">Named trigger (advanced)</option></optgroup></select></label>
          <div class="trigger-fields state-fields"><span class="hint">Remind me when an entity changes to a state, such as when the washing machine becomes idle.</span><label>Entity<span class="picker-host" data-picker="state_entity"></span><input name="state_entity" type="hidden"></label><label>New state<input name="state_to" list="state-options" maxlength="255" placeholder="Choose or type a state"><datalist id="state-options"></datalist></label></div>
          <div class="trigger-fields numeric-fields hidden"><span class="hint">Remind me when a sensor goes above or below a value, such as humidity rising above 70.</span><label>Entity<span class="picker-host" data-picker="numeric_entity"></span><input name="numeric_entity" type="hidden"></label><div class="fieldrow"><label>Above<input name="numeric_above" type="number" step="any"></label><label>Below<input name="numeric_below" type="number" step="any"></label></div></div>
          <div class="trigger-fields zone-fields hidden"><span class="hint">Remind me when a person or tracker enters or leaves a Home Assistant zone.</span><label>Person or tracker<span class="picker-host" data-picker="zone_entity"></span><input name="zone_entity" type="hidden"></label><label>Zone<span class="picker-host" data-picker="zone_zone"></span><input name="zone_zone" type="hidden"></label><label>Event<select name="zone_event"><option value="enter">Enters</option><option value="leave">Leaves</option></select></label></div>
          <div class="trigger-fields event-fields hidden"><div class="expert-note">Advanced: use this only when you know the Home Assistant event name.</div><label>Event type<input name="event_type" maxlength="128"></label></div>
          <div class="trigger-fields named-fields hidden"><div class="expert-note">Advanced: named triggers are intended for another integration or context engine.</div><label>Trigger ID<input name="trigger_id" maxlength="128" pattern="[a-z0-9][a-z0-9_.-]*"></label><label>Friendly label (optional)<input name="trigger_description" maxlength="255"></label></div>
        </div>
        <label class="notes">Notes / message (optional)<textarea name="message" maxlength="4000" placeholder="Add details to include with the reminder"></textarea></label>
        <details ${recurring || triggered ? "open" : ""}><summary>Advanced options</summary><div class="advanced">
          <details class="option-group"><summary>Delivery<span class="hint">Where reminders go and how quiet hours apply</span></summary><div class="option-content">
            <div id="owner"></div>
            <label>Send using<select name="delivery_mode"><option value="default">Use my defaults</option><option value="custom">Choose for this reminder</option></select></label>
            <div id="custom-delivery" class="hidden"><div class="checkrow channels"></div><label class="notify-label hidden">Standard phone notifications</label><label class="mobile-app-label hidden">Companion App notifications with Snooze, Done, and Dismiss actions<span class="hint">Choose registered mobile_app notify services. If a device rejects actions, the reminder is retried without buttons.</span></label><label class="voice-label hidden">Voice devices</label></div>
            <label>Quiet hours<select name="quiet_hours_policy"><option value="respect">Respect my quiet hours</option><option value="ignore">Ignore quiet hours (urgent)</option></select></label>
          </div></details>
          <details class="option-group"><summary>Completion &amp; dismissal<span class="hint">How to mark this reminder handled</span></summary><div class="option-content">
            <label>Require dismissal?<select name="acknowledgement_policy"><option value="default">Use my default</option><option value="required">Yes — keep reminding until dismissed</option><option value="not_required">No — dismissal is not required</option></select></label>
            <label><span><input name="complete_when_enabled" type="checkbox"> Complete automatically when Home Assistant detects it</span><span class="hint">Marks the reminder Done when the chosen condition happens. For example, complete a “close the garage” reminder when the door sensor changes to closed.</span></label>${this._contextTriggerEditor("complete_when", "Automatic completion condition")}
            <label><span><input name="allow_manual_completion" type="checkbox"> Allow “Done”</span><span class="hint">Done records that the task was completed. Dismiss only stops further reminders.</span></label>
          </div></details>
          <details class="option-group"><summary>Conditions<span class="hint">Wait for the right situation or limit when a trigger is active</span></summary><div class="option-content">
            <div class="context-option"><label><span><input name="deliver_when_enabled" type="checkbox"> Wait for the right context after the scheduled time</span><span class="hint">If the scheduled time is not suitable, wait until a condition is met. For example, a 6 pm reminder can wait until I arrive home.</span></label>${this._contextTriggerEditor("deliver_when", "Delivery condition")}</div>
            <div class="context-option"><label>Stop waiting after<select name="expires_after_preset"><option value="">Never</option><option value="1800">30 minutes</option><option value="3600">1 hour</option><option value="10800">3 hours</option><option value="custom">Custom</option></select></label><label class="expiry-custom hidden">Custom duration (minutes)<input name="expires_after_minutes" type="number" min="1" max="525600"></label><span class="hint">If the delivery condition is still not met, this occurrence expires and a recurring series continues normally.</span></div>
            <div class="trigger-advanced hidden"><div class="fieldrow"><label>Active from (optional)<input name="available_from" type="datetime-local"></label><label>Stop waiting after (optional)<input name="expires_at" type="datetime-local"></label></div></div>
          </div></details>
          <details class="option-group"><summary>Repeated reminders<span class="hint">What happens after a trigger or when a reminder is not handled</span></summary><div class="option-content">
            <div class="trigger-advanced hidden">
              <label>After this reminder triggers<select name="repeat_policy"><option value="once">Do not trigger again</option><option value="every_trigger">Trigger every time it happens</option><option value="rearm_after_acknowledgement">Trigger again after dismissal</option></select></label>
              <label class="awaiting-option hidden">If it happens again before I dismiss the reminder<select name="while_awaiting_acknowledgement"><option value="skip">Do not send another reminder</option><option value="deliver_new_occurrence">Send another reminder</option></select></label>
              <label>Minimum time between reminders<select name="cooldown_preset"><option value="0">No minimum</option><option value="300">5 minutes</option><option value="1800">30 minutes</option><option value="3600">1 hour</option><option value="21600">6 hours</option><option value="86400">1 day</option><option value="custom">Custom</option></select></label>
              <label class="cooldown-custom hidden">Custom minimum (seconds)<input name="cooldown_seconds" type="number" min="0" max="31536000" value="0"></label>
            </div>
            <label class="series-advanced">If Home Assistant was offline when this was due<select name="missed_occurrence_policy"><option value="remind_on_startup">Remind me when Home Assistant comes back online</option><option value="skip">Skip the missed occurrence</option></select></label>
            <label><span><input name="escalation_enabled" type="checkbox"> Keep reminding me until handled</span><span class="hint">Send follow-up reminders until you choose Done or Dismiss.</span></label><div class="escalation-config fieldrow hidden"><label>First follow-up after (minutes)<input name="escalation_initial" type="number" min="1" max="10080" value="30"></label><label>Repeat every (minutes)<input name="escalation_repeat" type="number" min="1" max="10080" value="60"></label><label>Maximum attempts<input name="escalation_max" type="number" min="1" max="20" value="3"></label></div>
          </div></details>
          <details class="option-group trigger-advanced hidden"><summary>Trigger behaviour<span class="hint">Advanced matching controls for triggered reminders</span></summary><div class="option-content">
            <div class="state-advanced"><div class="fieldrow"><label>Previous state (optional)<input name="state_from" list="state-options" placeholder="Choose or type a state"></label><label>Attribute (advanced, optional)<input name="state_attribute" list="state-attribute-options"><datalist id="state-attribute-options"></datalist></label></div></div>
            <div class="numeric-advanced hidden"><label>Attribute (advanced, optional)<input name="numeric_attribute" list="numeric-attribute-options"><datalist id="numeric-attribute-options"></datalist></label></div>
            <label class="duration-option">Must remain matching for (seconds)<input name="for_seconds" type="number" min="0" max="31536000" value="0"></label>
            <label><span><input name="fire_if_already_matching" type="checkbox"> Trigger immediately if the condition is already true</span><span class="hint">Off by default. When disabled, this waits for the next matching change instead of triggering after creation or restart.</span></label>
            <label class="event-data hidden">Event data (advanced, optional JSON object)<textarea name="event_data" placeholder='{"type":"printing_started"}'></textarea></label>
          </div></details>
        </div></details>
        <div class="behavior-summary" aria-live="polite"><strong>This reminder will:</strong><ul></ul></div>
        <div class="form-error hidden" role="alert"></div>
        <div class="dialog-actions"><button type="button" class="secondary cancel">Cancel</button><button type="submit">Save</button></div>
      </form></div>`;
    const form = dialog.querySelector("form");
    form._editingReminder = reminder;
    form.dataset.recurring = String(recurring);
    form.elements.title.value = source?.title || "";
    form.elements.message.value = source?.message || "";
    form.elements.activation_type.value = triggered ? "trigger" : "time";
    form.elements.date.value = dueParts.date;
    form.elements.time.value = dueParts.time;
    if (form.elements.repeat) form.elements.repeat.checked = recurring;
    for (const day of WEEKDAYS) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox"; input.name = "weekday"; input.value = day;
      input.checked = rule?.weekdays?.includes(day) || false;
      label.append(input, this._capitalize(day));
      dialog.querySelector(".weekdays").append(label);
    }
    form.elements.frequency.value = rule?.frequency || "daily";
    form.elements.interval.value = rule?.interval || 1;
    form.elements.monthly_mode.value = rule?.monthly_mode || "day_of_month";
    form.elements.day_of_month.value = rule?.day_of_month || Number(dueParts.date.slice(8, 10)) || 1;
    form.elements.monthly_week.value = rule?.monthly_week || 1;
    form.elements.monthly_weekday.value = rule?.monthly_weekday || "monday";
    form.elements.end_date.value = rule?.end_date || "";
    form.elements.occurrence_count.value = rule?.occurrence_count || "";
    form.elements.timezone.value = zone;
    form.elements.acknowledgement_policy.value = source?.acknowledgement_policy || "default";
    form.elements.quiet_hours_policy.value = source?.quiet_hours_policy || "respect";
    form.elements.deliver_when_enabled.checked = Boolean(source?.deliver_when);
    form.elements.complete_when_enabled.checked = Boolean(source?.complete_when);
    form.elements.allow_manual_completion.checked = Boolean(source?.allow_manual_completion);
    this._setupContextTrigger(form, "deliver_when", source?.deliver_when || {});
    this._setupContextTrigger(form, "complete_when", source?.complete_when || {});
    form.elements.escalation_enabled.checked = Boolean(source?.escalation);
    form.elements.escalation_initial.value = source?.escalation?.initial_delay_minutes || 30;
    form.elements.escalation_repeat.value = source?.escalation?.repeat_minutes || 60;
    form.elements.escalation_max.value = source?.escalation?.max_attempts || 3;
    const trigger = source?.trigger || {};
    form.elements.trigger_type.value = trigger.type || "state";
    this._setupEntityPicker(form, "state_entity", null, trigger.entity_id, (entityId) => this._syncStateMetadata(form, entityId));
    this._setupEntityPicker(form, "numeric_entity", null, trigger.entity_id, (entityId) => this._syncAttributeOptions(form, "numeric-attribute-options", entityId));
    this._setupEntityPicker(form, "zone_entity", ["person", "device_tracker"], trigger.entity_id);
    this._setupEntityPicker(form, "zone_zone", ["zone"], trigger.zone_entity_id);
    this._syncStateMetadata(form, trigger.type === "state" ? trigger.entity_id : "");
    this._syncAttributeOptions(form, "numeric-attribute-options", trigger.type === "numeric_state" ? trigger.entity_id : "");
    form.elements.state_to.value = trigger.type === "state" ? (trigger.to ?? "") : "";
    form.elements.state_from.value = trigger.from ?? "";
    form.elements.state_attribute.value = trigger.type === "state" ? (trigger.attribute ?? "") : "";
    form.elements.numeric_above.value = trigger.above ?? "";
    form.elements.numeric_below.value = trigger.below ?? "";
    form.elements.numeric_attribute.value = trigger.type === "numeric_state" ? (trigger.attribute ?? "") : "";
    form.elements.zone_event.value = trigger.event || "enter";
    form.elements.event_type.value = trigger.event_type || "";
    form.elements.event_data.value = trigger.event_data ? JSON.stringify(trigger.event_data, null, 2) : "";
    form.elements.trigger_id.value = trigger.trigger_id || "";
    form.elements.trigger_description.value = source?.trigger_description || "";
    form.elements.for_seconds.value = trigger.for_seconds || 0;
    form.elements.fire_if_already_matching.checked = source?.fire_if_already_matching || false;
    form.elements.repeat_policy.value = source?.repeat_policy || "once";
    form.elements.while_awaiting_acknowledgement.value = source?.while_awaiting_acknowledgement || "skip";
    const cooldown = source?.cooldown_seconds || 0;
    const presets = [0, 300, 1800, 3600, 21600, 86400];
    form.elements.cooldown_preset.value = presets.includes(cooldown) ? String(cooldown) : "custom";
    form.elements.cooldown_seconds.value = cooldown;
    form.elements.available_from.value = this._localDateTimeValue(source?.available_from);
    form.elements.expires_at.value = this._localDateTimeValue(source?.expires_at);
    const expiry = source?.expires_after_seconds;
    const expiryPresets = [1800, 3600, 10800];
    form.elements.expires_after_preset.value = expiry == null ? "" : expiryPresets.includes(expiry) ? String(expiry) : "custom";
    form.elements.expires_after_minutes.value = expiry ? Math.ceil(expiry / 60) : 60;
    // The form displays only minutes. Leave untouched instants, snoozes and
    // non-minute expiry windows on the server at their original precision.
    form._initialTimes = Object.fromEntries(
      ["date", "time", "available_from", "expires_at", "expires_after_preset", "expires_after_minutes"]
        .map((name) => [name, form.elements[name].value]),
    );
    form.elements.missed_occurrence_policy.value = source?.missed_occurrence_policy || "remind_on_startup";
    if (this._hass.user?.is_admin) {
      const label = document.createElement("label");
      label.textContent = "Recipient";
      const select = this._userSelect(source?.user_id || this._hass.user.id);
      if (reminder?.user_id && select.value !== reminder.user_id) {
        const owner = new Option("Current recipient (not in the user list)", reminder.user_id, true, true);
        owner.disabled = true;
        select.add(owner);
        select.value = reminder.user_id;
      }
      select.name = "user_id";
      label.append(select);
      dialog.querySelector("#owner").append(label);
    }
    const policy = source?.delivery_policy;
    form.elements.delivery_mode.value = policy ? "custom" : "default";
    for (const [value, text] of CHANNELS) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox"; input.name = "channel"; input.value = value;
      input.checked = policy?.channels?.includes(value) || false;
      input.onchange = () => this._syncDelivery(dialog);
      label.append(input, text);
      dialog.querySelector(".channels").append(label);
    }
    const notify = this._entitySelect("notify", policy?.notify_targets || []);
    notify.name = "notify_targets";
    dialog.querySelector(".notify-label").append(notify);
    const mobileApps = this._mobileAppServiceSelect(policy?.mobile_app_services || []);
    mobileApps.name = "mobile_app_services";
    dialog.querySelector(".mobile-app-label").append(mobileApps);
    if (!this._hass.user?.is_admin) {
      // Explicit mobile_app services have no HA per-user authorization API.
      // Do not offer controls that the backend must reject for non-admins.
      dialog.querySelector(".mobile-app-label").classList.add("hidden");
      mobileApps.disabled = true;
    }
    const voice = this._entitySelect("assist_satellite", policy?.voice_targets || []);
    voice.name = "voice_targets";
    dialog.querySelector(".voice-label").append(voice);
    for (const button of dialog.querySelectorAll("[data-quick]")) {
      if (button.dataset.quick === "later" && !quickTimeParts("later", this._hass.config.time_zone)) {
        button.disabled = true;
        button.title = "No later-today time is available; choose a date or tomorrow morning.";
      }
      button.onclick = () => {
        const now = Date.now();
        const parts = quickTimeParts(button.dataset.quick, this._hass.config.time_zone, now);
        if (!parts) {
          button.disabled = true;
          button.title = "No later-today time is available; choose a date or tomorrow morning.";
          return;
        }
        form.elements.date.value = parts.date; form.elements.time.value = parts.time;
        form._relativeDue = relativeQuickDue(button.dataset.quick, now);
        for (const other of dialog.querySelectorAll("[data-quick]")) other.classList.toggle("selected", other === button);
        this._updateBehaviorSummary(form);
      };
    }
    for (const button of dialog.querySelectorAll("[data-days]")) button.onclick = () => {
      const selected = button.dataset.days === "weekday" ? WEEKDAYS.slice(0, 5) : WEEKDAYS.slice(5);
      for (const input of form.querySelectorAll("[name=weekday]")) input.checked = selected.includes(input.value);
      this._updateBehaviorSummary(form);
    };
    if (form.elements.repeat) form.elements.repeat.onchange = () => {
      const repeating = form.elements.repeat.checked;
      if (reminder?.recurring) {
        // Use the next actual date, never the (possibly years-old) series anchor.
        if (!repeating) {
          form._seriesTime = { date: form.elements.date.value, time: form.elements.time.value };
          const next = reminder.due && Date.parse(reminder.due) > Date.now()
            ? zonedInputParts(reminder.due, this._hass.config.time_zone) : { date: "", time: "" };
          form.elements.date.value = next.date;
          form.elements.time.value = next.time;
        } else if (form._seriesTime) {
          form.elements.date.value = form._seriesTime.date;
          form.elements.time.value = form._seriesTime.time;
        }
      }
      this._syncRecurrence(form, repeating);
      this._syncTimeRequired(form);
      this._updateBehaviorSummary(form);
    };
    form.elements.activation_type.onchange = () => this._syncActivation(form);
    form.elements.trigger_type.onchange = () => this._syncTriggerType(form);
    form.elements.repeat_policy.onchange = () => this._syncTriggerType(form);
    form.elements.cooldown_preset.onchange = () => this._syncTriggerType(form);
    form.elements.expires_after_preset.onchange = () => this._syncAdvancedContexts(form);
    form.elements.frequency.onchange = () => this._syncRecurrence(form, true);
    form.elements.monthly_mode.onchange = () => this._syncRecurrence(form, true);
    form.elements.delivery_mode.onchange = () => this._syncDelivery(dialog);
    for (const name of ["deliver_when_enabled", "complete_when_enabled"]) form.elements[name].onchange = () => this._syncAdvancedContexts(form);
    form.elements.escalation_enabled.onchange = () => {
      if (form.elements.escalation_enabled.checked) form.elements.acknowledgement_policy.value = "required";
      this._syncAdvancedContexts(form);
    };
    dialog.querySelector(".preview-button").onclick = () => this._previewRecurrence(form);
    this._syncRecurrence(form, recurring);
    this._syncActivation(form);
    this._syncAdvancedContexts(form);
    this._syncDelivery(dialog);
    const updateSummary = (event) => {
      if (["date", "time"].includes(event?.target?.name)) {
        form._relativeDue = null;
        for (const button of form.querySelectorAll("[data-quick]")) button.classList.remove("selected");
        this._syncTimeRequired(form);
      }
      this._updateBehaviorSummary(form);
    };
    form.addEventListener("input", updateSummary);
    form.addEventListener("change", updateSummary);
    updateSummary();
    // Respect unsaved edits even when the user presses Escape or uses Cancel.
    form._initialSnapshot = this._formSnapshot(form);
    const closeForm = () => {
      if (form._saving) return;
      if (this._formSnapshot(form) !== form._initialSnapshot
          && !globalThis.confirm("Discard unsaved reminder changes?")) return;
      dialog.close();
    };
    dialog.querySelector(".cancel").onclick = closeForm;
    const onCancel = (event) => {
      if (form._saving) {
        event.preventDefault();
        return;
      }
      if (this._formSnapshot(form) !== form._initialSnapshot
          && !globalThis.confirm("Discard unsaved reminder changes?")) {
        event.preventDefault();
      }
    };
    dialog.addEventListener("cancel", onCancel);
    dialog.addEventListener("close", () => {
      this._cancelSchedulePreview(form);
      dialog.removeEventListener("cancel", onCancel);
    }, { once: true });
    form.onsubmit = (event) => { event.preventDefault(); this._saveReminder(dialog, form, reminder); };
    this._showDialog(dialog);
    form.elements.title.focus();
  }

  _showDialog(dialog, preferenceSession = undefined) {
    const session = dialog._session = {};
    dialog._preferencesSession = preferenceSession;
    dialog._deliveryTest = undefined;
    const opener = this.shadowRoot?.activeElement;
    const label = dialog.querySelector?.("h2")?.textContent;
    if (label) dialog.setAttribute?.("aria-label", label);
    dialog.addEventListener?.("close", () => {
      if (dialog._session === session && !dialog.open) opener?.focus?.();
    }, { once: true });
    dialog.showModal();
  }

  _formSnapshot(form) {
    const data = [];
    for (const input of form.querySelectorAll?.("input,select,textarea") || []) {
      // HA entity pickers write their editable values into hidden inputs.
      if (input.disabled) continue;
      const value = input.type === "checkbox" || input.type === "radio"
        ? Boolean(input.checked)
        : input.multiple
          ? [...input.selectedOptions].map((option) => option.value)
          : input.value;
      data.push([input.name || input.id, value]);
    }
    // Native HA selector values are stored separately from ordinary inputs.
    if (form._nativeRules) data.push(["nativeRules", form._nativeRules]);
    return JSON.stringify(data);
  }

  _syncRecurrence(form, active) {
    form.querySelector("#recurrence").classList.toggle("hidden", !active);
    const frequency = form.elements.frequency.value;
    form.querySelector("#weekly").classList.toggle("hidden", !active || frequency !== "weekly");
    form.querySelector("#monthly").classList.toggle("hidden", !active || frequency !== "monthly");
    const mode = form.elements.monthly_mode.value;
    form.querySelector(".day-field").classList.toggle("hidden", mode !== "day_of_month");
    form.querySelector(".week-field").classList.toggle("hidden", mode !== "nth_weekday");
    for (const item of form.querySelectorAll(".weekday-field")) item.classList.toggle("hidden", !["nth_weekday", "last_weekday"].includes(mode));
    form.querySelector(".series-advanced")?.classList.toggle("hidden", !active);
  }

  _syncActivation(form) {
    const triggered = form.elements.activation_type.value === "trigger";
    form.querySelector("#time-activation").classList.toggle("hidden", triggered);
    form.querySelector("#trigger-activation").classList.toggle("hidden", !triggered);
    for (const item of form.querySelectorAll(".trigger-advanced")) item.classList.toggle("hidden", !triggered);
    form.querySelector(".repeat-toggle")?.classList.toggle("hidden", triggered);
    this._syncTimeRequired(form);
    // Hide the time controls without discarding the user's repeat choice.
    this._syncRecurrence(form, !triggered && Boolean(form.elements.repeat?.checked ?? form.dataset.recurring === "true"));
    this._syncTriggerType(form);
    for (const item of form.querySelectorAll(".context-option")) item.classList.toggle("hidden", triggered);
  }

  _syncTimeRequired(form) {
    const original = form._editingReminder;
    const noSchedule = original?.activation_type === "time" && !original.due && !original.recurring;
    const required = form.elements.activation_type.value === "time"
      && (!noSchedule || form.elements.repeat?.checked || Boolean(form.elements.date.value || form.elements.time.value));
    form.elements.date.required = required;
    form.elements.time.required = required;
  }

  _syncTriggerType(form) {
    const triggered = form.elements.activation_type.value === "trigger";
    const type = form.elements.trigger_type.value;
    for (const [name, value] of [["state", "state"], ["numeric", "numeric_state"], ["zone", "zone"], ["event", "event"], ["named", "named"]]) {
      form.querySelector(`.${name}-fields`)?.classList.toggle("hidden", type !== value);
    }
    form.querySelector(".state-advanced").classList.toggle("hidden", type !== "state");
    form.querySelector(".numeric-advanced").classList.toggle("hidden", type !== "numeric_state");
    form.querySelector(".duration-option").classList.toggle("hidden", !["state", "numeric_state"].includes(type));
    form.querySelector("[name=fire_if_already_matching]").closest("label").classList.toggle("hidden", !["state", "numeric_state", "zone"].includes(type));
    form.querySelector(".event-data").classList.toggle("hidden", type !== "event");
    form.querySelector(".awaiting-option").classList.toggle("hidden", form.elements.repeat_policy.value !== "every_trigger");
    form.querySelector(".cooldown-custom").classList.toggle("hidden", form.elements.cooldown_preset.value !== "custom");
    form.elements.event_type.required = triggered && type === "event";
    form.elements.trigger_id.required = triggered && type === "named";
    form.elements.state_entity.required = triggered && type === "state";
    form.elements.numeric_entity.required = triggered && type === "numeric_state";
    form.elements.zone_entity.required = triggered && type === "zone";
    form.elements.zone_zone.required = triggered && type === "zone";
  }

  _syncDelivery(dialog) {
    const form = dialog.querySelector("form");
    const custom = form.elements.delivery_mode.value === "custom";
    dialog.querySelector("#custom-delivery").classList.toggle("hidden", !custom);
    const selected = [...form.querySelectorAll("[name=channel]:checked")].map((input) => input.value);
    dialog.querySelector(".notify-label").classList.toggle("hidden", !selected.includes("phone"));
    dialog.querySelector(".mobile-app-label").classList.toggle("hidden", !this._hass.user?.is_admin || !selected.includes("phone"));
    dialog.querySelector(".voice-label").classList.toggle("hidden", !selected.includes("voice"));
  }

  _exactScheduleInstant(form) {
    if (form._relativeDue) return form._relativeDue;
    const due = form._editingReminder?.due;
    if (!due) return null;
    // The form shows only minutes. A change of schedule type alone must
    // preserve hidden seconds and the original offset in a repeated hour.
    const shown = zonedInputParts(due, this._hass.config.time_zone);
    return shown.date === form.elements.date.value && shown.time === form.elements.time.value ? due : null;
  }

  _recurrenceData(form) {
    const local = localDateTime(form.elements.date.value, form.elements.time.value);
    const anchor = form._editingReminder?.recurrence?.anchor_local;
    const instant = !anchor && form.elements.timezone.value === this._hass.config.time_zone
      ? this._exactScheduleInstant(form) : null;
    const data = {
      first_reminder: anchor?.slice(0, 16) === local.slice(0, 16) ? anchor : instant || local,
      frequency: form.elements.frequency.value,
      interval: Number(form.elements.interval.value),
      timezone: form.elements.timezone.value,
    };
    if (data.frequency === "weekly") data.weekdays = [...form.querySelectorAll("[name=weekday]:checked")].map((input) => input.value);
    if (data.frequency === "monthly") {
      data.monthly_mode = form.elements.monthly_mode.value;
      if (data.monthly_mode === "day_of_month") data.day_of_month = Number(form.elements.day_of_month.value);
      if (["nth_weekday", "last_weekday"].includes(data.monthly_mode)) data.monthly_weekday = form.elements.monthly_weekday.value;
      if (data.monthly_mode === "nth_weekday") data.monthly_week = Number(form.elements.monthly_week.value);
    }
    if (form.elements.end_date.value) data.end_date = form.elements.end_date.value;
    if (form.elements.occurrence_count.value) data.occurrence_count = Number(form.elements.occurrence_count.value);
    return data;
  }

  _recurrenceChanged(data, rule) {
    if (!rule) return true;
    const stored = {
      first_reminder: String(rule.anchor_local).slice(0, 19),
      frequency: rule.frequency,
      interval: rule.interval,
      timezone: rule.timezone,
    };
    if (rule.frequency === "weekly") stored.weekdays = WEEKDAYS.filter((day) => rule.weekdays.includes(day));
    if (rule.frequency === "monthly") {
      stored.monthly_mode = rule.monthly_mode;
      if (rule.monthly_mode === "day_of_month") stored.day_of_month = rule.day_of_month;
      if (["nth_weekday", "last_weekday"].includes(rule.monthly_mode)) stored.monthly_weekday = rule.monthly_weekday;
      if (rule.monthly_mode === "nth_weekday") stored.monthly_week = rule.monthly_week;
    }
    stored.end_date = rule.end_date || null;
    stored.occurrence_count = rule.occurrence_count || null;
    return Object.entries(stored).some(([key, value]) => {
      if (key === "first_reminder") return String(data[key]).slice(0, 19) !== value;
      if (key === "weekdays") return JSON.stringify(data[key]) !== JSON.stringify(value);
      return (data[key] ?? null) !== value;
    });
  }

  _triggerData(form, prefix = "") {
    const field = (name) => form.elements[prefix ? `${prefix}_${name}` : name];
    const type = field("trigger_type").value;
    const trigger = { type };
    if (type === "state") {
      trigger.entity_id = field("state_entity").value;
      if (!trigger.entity_id) throw new Error("Choose an entity for the state trigger");
      if (field("state_from").value !== "") trigger.from = field("state_from").value;
      if (field("state_to").value !== "") trigger.to = field("state_to").value;
      if (field("state_attribute").value.trim()) trigger.attribute = field("state_attribute").value.trim();
      if (trigger.from === undefined && trigger.to === undefined && !trigger.attribute) throw new Error("State trigger needs a new state, previous state, or attribute");
    } else if (type === "numeric_state") {
      trigger.entity_id = field("numeric_entity").value;
      if (!trigger.entity_id) throw new Error("Choose an entity for the numeric trigger");
      if (field("numeric_above").value !== "") trigger.above = Number(field("numeric_above").value);
      if (field("numeric_below").value !== "") trigger.below = Number(field("numeric_below").value);
      if (trigger.above === undefined && trigger.below === undefined) throw new Error("Enter an Above or Below value");
      if (field("numeric_attribute").value.trim()) trigger.attribute = field("numeric_attribute").value.trim();
    } else if (type === "zone") {
      trigger.entity_id = field("zone_entity").value;
      trigger.zone_entity_id = field("zone_zone").value;
      if (!trigger.entity_id) throw new Error("Choose a person or tracker");
      if (!trigger.zone_entity_id) throw new Error("Choose a zone");
      trigger.event = field("zone_event").value;
    } else if (type === "event") {
      trigger.event_type = field("event_type").value.trim();
      if (!trigger.event_type) throw new Error("Enter an event type");
      if (field("event_data").value.trim()) {
        trigger.event_data = JSON.parse(field("event_data").value);
        if (!trigger.event_data || Array.isArray(trigger.event_data) || typeof trigger.event_data !== "object") throw new Error("Event data must be a JSON object");
      }
    } else {
      trigger.trigger_id = field("trigger_id").value.trim().toLowerCase();
      if (!trigger.trigger_id) throw new Error("Enter a trigger ID");
    }
    if (["state", "numeric_state"].includes(type) && Number(field("for_seconds").value)) trigger.for_seconds = Number(field("for_seconds").value);
    return trigger;
  }

  _setupContextTrigger(form, prefix, trigger) {
    const field = (name) => form.elements[`${prefix}_${name}`];
    field("trigger_type").value = trigger.type || "state";
    this._setupEntityPicker(form, `${prefix}_state_entity`, null, trigger.type === "state" ? trigger.entity_id : "");
    this._setupEntityPicker(form, `${prefix}_numeric_entity`, null, trigger.type === "numeric_state" ? trigger.entity_id : "");
    this._setupEntityPicker(form, `${prefix}_zone_entity`, ["person", "device_tracker"], trigger.type === "zone" ? trigger.entity_id : "");
    this._setupEntityPicker(form, `${prefix}_zone_zone`, ["zone"], trigger.zone_entity_id || "");
    field("state_from").value = trigger.from ?? "";
    field("state_to").value = trigger.to ?? "";
    field("state_attribute").value = trigger.type === "state" ? (trigger.attribute ?? "") : "";
    field("numeric_above").value = trigger.above ?? "";
    field("numeric_below").value = trigger.below ?? "";
    field("numeric_attribute").value = trigger.type === "numeric_state" ? (trigger.attribute ?? "") : "";
    field("zone_event").value = trigger.event || "enter";
    field("event_type").value = trigger.event_type || "";
    field("event_data").value = trigger.event_data ? JSON.stringify(trigger.event_data, null, 2) : "";
    field("trigger_id").value = trigger.trigger_id || "";
    field("for_seconds").value = trigger.for_seconds || 0;
    field("trigger_type").onchange = () => this._syncContextTrigger(form, prefix);
    this._syncContextTrigger(form, prefix);
  }

  _syncContextTrigger(form, prefix) {
    const enabled = form.elements[`${prefix}_enabled`].checked;
    const type = form.elements[`${prefix}_trigger_type`].value;
    form.querySelector(`.${prefix}-config`).classList.toggle("hidden", !enabled);
    for (const [name, value] of [["state", "state"], ["numeric", "numeric_state"], ["zone", "zone"], ["event", "event"], ["named", "named"]]) {
      form.querySelector(`.${prefix}-${name}-fields`).classList.toggle("hidden", type !== value);
    }
    form.querySelector(`.${prefix}-duration-option`).classList.toggle("hidden", !["state", "numeric_state"].includes(type));
    for (const [name, value] of [["state_entity", "state"], ["numeric_entity", "numeric_state"], ["zone_entity", "zone"], ["zone_zone", "zone"], ["event_type", "event"], ["trigger_id", "named"]]) {
      form.elements[`${prefix}_${name}`].required = enabled && type === value;
    }
  }

  _syncAdvancedContexts(form) {
    this._syncContextTrigger(form, "deliver_when");
    this._syncContextTrigger(form, "complete_when");
    form.querySelector(".escalation-config").classList.toggle("hidden", !form.elements.escalation_enabled.checked);
    form.querySelector(".expiry-custom").classList.toggle("hidden", form.elements.expires_after_preset.value !== "custom");
  }

  async _previewRecurrence(form) {
    const host = form.querySelector(".preview");
    const data = this._recurrenceData(form);
    const request = JSON.stringify(data);
    host.dataset.request = request;
    const current = () => form.isConnected && host.dataset.request === request;
    host.classList.remove("hidden");
    host.textContent = "Loading preview...";
    try {
      const result = await this._call("preview_recurrence", data);
      if (!current()) return;
      host.textContent = result.occurrences.length
        ? result.occurrences.map((value) => this._formatDate(value)).join(" · ")
        : "This rule has no future occurrences.";
    } catch (error) {
      if (current()) host.textContent = error.message || String(error);
    }
  }

  _cancelSchedulePreview(form) {
    if (!form?._schedulePreview) return;
    clearTimeout(form._schedulePreview.timer);
    form._schedulePreview = null;
  }

  _nextOccurrenceSummary(form, rule) {
    const key = JSON.stringify(rule);
    if (form._schedulePreview?.key === key) return form._schedulePreview.text;
    this._cancelSchedulePreview(form);
    const preview = { key, text: "check the next occurrence with Home Assistant" };
    form._schedulePreview = preview;
    const current = () => form.isConnected && form._schedulePreview === preview;
    preview.timer = setTimeout(async () => {
      if (!current()) return;
      try {
        const { occurrences } = await this._call("preview_recurrence", { ...rule, limit: 1 });
        if (!current()) return;
        preview.text = occurrences.length
          ? `schedule the next occurrence ${scheduledInstantSummary(occurrences[0], rule.timezone, this._hass.locale?.language)}`
          : "have no future occurrences with this schedule";
      } catch {
        if (!current()) return;
        preview.text = "need a valid repeat schedule to show the next occurrence";
      }
      this._updateBehaviorSummary(form);
    }, 250);
    return preview.text;
  }

  _updateBehaviorSummary(form) {
    const list = form.querySelector(".behavior-summary ul");
    const triggered = form.elements.activation_type.value === "trigger";
    const recurring = !triggered && Boolean(form.elements.repeat?.checked ?? form.dataset.recurring === "true");
    const original = form._editingReminder;
    const completeTime = form.elements.date.value && form.elements.time.value;
    const rule = recurring && completeTime ? this._recurrenceData(form) : null;
    const changed = rule && this._recurrenceChanged(rule, original?.recurrence);
    const preview = form.querySelector(".preview");
    if (preview?.dataset.request && preview.dataset.request !== JSON.stringify(rule)) {
      delete preview.dataset.request;
      preview.classList.add("hidden");
    }
    if (!changed || original?.paused) this._cancelSchedulePreview(form);
    const lines = [];
    if (triggered) lines.push(`activate when the selected ${form.elements.trigger_type.value.replaceAll("_", " ")} condition happens`);
    else if (completeTime) {
      const timezone = recurring ? (form.elements.timezone.value || this._hass.config.time_zone) : this._hass.config.time_zone;
      const language = this._hass.locale?.language;
      const unchanged = original && Boolean(original.recurring) === recurring && original.activation_type !== "trigger" && (recurring
        ? !changed
        : !form._relativeDue && form.elements.date.value === form._initialTimes?.date
          && form.elements.time.value === form._initialTimes?.time);
      if (original?.paused) lines.push("stay paused until you resume the series");
      else if (changed) lines.push(this._nextOccurrenceSummary(form, rule));
      else if (unchanged && original.status === "waiting_for_context") lines.push("keep the current occurrence while checking its delivery rules");
      else if (unchanged && (!original.due || original.status !== "pending")) lines.push("keep the current status without scheduling another delivery");
      else {
        const instant = unchanged ? original.due : this._exactScheduleInstant(form);
        const next = instant
          ? scheduledInstantSummary(instant, timezone, language)
          : scheduledLocalSummary(form.elements.date.value, form.elements.time.value, timezone, language);
        lines.push(`schedule the next occurrence ${next}`);
      }
    } else if (form._editingReminder) lines.push("keep the current status without scheduling another delivery");
    const recipient = form.elements.user_id;
    if (recipient?.selectedOptions.length) {
      const transfer = form._editingReminder && recipient.value !== form._editingReminder.user_id;
      lines.push(`${transfer ? "transfer this reminder and its history to" : "keep this reminder for"} ${recipient.selectedOptions[0].text}`);
    }
    if (recurring) {
      if (changed && original?.recurrence) {
        lines.push("keep previous history when the repeat schedule changes");
      }
      const frequency = form.elements.frequency.value;
      const interval = Number(form.elements.interval.value || 1);
      lines.push(interval === 1 ? `repeat ${frequency}` : `repeat every ${interval} ${frequency.replace("daily", "days").replace("weekly", "weeks").replace("monthly", "months").replace("yearly", "years")}`);
    }
    lines.push(form.elements.delivery_mode.value === "default" ? "use your delivery defaults" : "use the selected delivery channels");
    if (!triggered && form.elements.deliver_when_enabled.checked) lines.push("wait until the selected delivery condition is met");
    if (form.elements.complete_when_enabled.checked) lines.push("mark itself Done when the completion condition is met");
    if (form.elements.escalation_enabled.checked) lines.push(`remind you again after ${form.elements.escalation_initial.value} minutes, up to ${form.elements.escalation_max.value} times, until handled`);
    const expiry = form.elements.expires_after_preset.value;
    if (!triggered && expiry) lines.push(`stop waiting after ${expiry === "custom" ? `${form.elements.expires_after_minutes.value || 0} minutes` : this._duration(Number(expiry))}`);
    list.replaceChildren(...lines.map((text) => { const item = document.createElement("li"); item.textContent = text; return item; }));
  }

  async _saveReminder(dialog, form, reminder, nativeState = null) {
    if (form._saving) return;
    const session = dialog._session;
    const active = () => dialog._session === session && dialog.open !== false;
    form._saving = true;
    const save = form.querySelector("[type=submit]");
    const errorHost = form.querySelector(".form-error");
    errorHost.textContent = "";
    errorHost.classList.add("hidden");
    save.disabled = true;
    try {
    const triggered = form.elements.activation_type.value === "trigger";
    const recurring = !triggered && Boolean(form.elements.repeat?.checked ?? reminder?.recurring);
    const data = {
      title: form.elements.title.value,
      message: form.elements.message.value || null,
      acknowledgement_policy: form.elements.acknowledgement_policy.value,
      quiet_hours_policy: form.elements.quiet_hours_policy.value,
      delivery_mode: form.elements.delivery_mode.value,
      allow_manual_completion: form.elements.allow_manual_completion.checked,
    };
    const expiryPreset = form.elements.expires_after_preset.value;
    if (!triggered && expiryPreset) data.expires_after_seconds = expiryPreset === "custom"
      ? Number(form.elements.expires_after_minutes.value) * 60
      : Number(expiryPreset);
    else if (!triggered && reminder) data.expires_after_seconds = null;
    if (reminder && form._initialTimes
        && form.elements.expires_after_preset.value === form._initialTimes.expires_after_preset
        && form.elements.expires_after_minutes.value === form._initialTimes.expires_after_minutes) {
      delete data.expires_after_seconds;
    }
    const recipient = form.elements.user_id;
    if (recipient && (!reminder || recipient.value !== reminder.user_id)) {
      if (reminder && !globalThis.confirm(`Transfer this reminder and its history to ${recipient.selectedOptions[0].text}?`)) return;
      data.user_id = recipient.value;
    }
    if (data.delivery_mode === "custom") {
      data.channels = [...form.querySelectorAll("[name=channel]:checked")].map((input) => input.value);
      data.notify_targets = this._selected(form.elements.notify_targets);
      data.mobile_app_services = this._selected(form.elements.mobile_app_services);
      data.voice_targets = this._selected(form.elements.voice_targets);
    }
    if (!triggered && form.elements.deliver_when_enabled.checked) data.deliver_when = this._triggerData(form, "deliver_when");
    else if (reminder) data.deliver_when = null;
    if (form.elements.complete_when_enabled.checked) data.complete_when = this._triggerData(form, "complete_when");
    else if (reminder) data.complete_when = null;
    if (form.elements.escalation_enabled.checked) data.escalation = { initial_delay_minutes: Number(form.elements.escalation_initial.value), repeat_minutes: Number(form.elements.escalation_repeat.value), max_attempts: Number(form.elements.escalation_max.value) };
    else if (reminder) data.escalation = null;
    if (triggered) {
      data.trigger = this._triggerData(form);
      data.repeat_policy = form.elements.repeat_policy.value;
      data.fire_if_already_matching = form.elements.fire_if_already_matching.checked;
      data.while_awaiting_acknowledgement = form.elements.while_awaiting_acknowledgement.value;
      data.cooldown_seconds = form.elements.cooldown_preset.value === "custom" ? Number(form.elements.cooldown_seconds.value) : Number(form.elements.cooldown_preset.value);
      if (form.elements.trigger_description.value) data.trigger_description = form.elements.trigger_description.value;
      else if (reminder) data.trigger_description = null;
      for (const name of ["available_from", "expires_at"]) {
        const value = form.elements[name].value;
        if (reminder ? value !== form._initialTimes?.[name] : value) data[name] = value || null;
      }
    } else {
      if (reminder && recurring !== Boolean(reminder.recurring)) data.repeat_schedule = recurring;
      if (recurring) {
        const recurrenceData = this._recurrenceData(form);
        if (reminder) {
          recurrenceData.end_date = form.elements.end_date.value || null;
          recurrenceData.occurrence_count = form.elements.occurrence_count.value ? Number(form.elements.occurrence_count.value) : null;
        }
        if (!reminder || this._recurrenceChanged(recurrenceData, reminder.recurrence)) Object.assign(data, recurrenceData);
      } else if (!reminder || reminder.recurring || reminder.activation_type === "trigger" || form._relativeDue
          || form.elements.date.value !== form._initialTimes?.date
          || form.elements.time.value !== form._initialTimes?.time) {
        data.due = this._exactScheduleInstant(form) || localDateTime(form.elements.date.value, form.elements.time.value);
      }
      if (recurring) data.missed_occurrence_policy = form.elements.missed_occurrence_policy.value;
    }
      if (reminder) {
        data.reminder_id = reminder.id;
        data.activation_type = triggered ? "trigger" : "time";
      }
      const action = reminder ? "update" : triggered ? "create_triggered" : recurring ? "create_recurring" : "create";
      if (nativeState) await this._saveNative(action, data, nativeState);
      else await this._call(action, data);
      if (!active()) return;
      // Close once committed. A refresh error must not imply that Save failed:
      // retrying Create at that point would produce a duplicate reminder.
      dialog.close();
      try { await this._load(); }
      catch (error) { this._showError(error); }
    } catch (error) {
      if (!active()) return;
      errorHost.textContent = error?.message || String(error);
      errorHost.classList.remove("hidden");
      errorHost.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } finally {
      form._saving = false;
      save.disabled = false;
    }
  }

  _openSnooze(reminder, occurrenceId = null) {
    const dialog = this.shadowRoot.querySelector("#dialog");
    const triggered = reminder.activation_type === "trigger" && !occurrenceId;
    const hint = triggered
      ? reminder.occurrence_history?.some((item) => item.id === reminder.current_occurrence_id && item.status === "delivered")
        ? "Choose a time to repeat this notification, or wait for the next trigger."
        : "Matching triggers are ignored until the snooze ends. The next matching change will activate the reminder."
      : reminder.recurring
        ? "Only this occurrence moves; the series stays anchored."
        : reminder.title;
    dialog.innerHTML = `<div class="dialog"><h2>Snooze</h2><p class="hint"></p><div class="quick"><button data-seconds="600">10 minutes</button><button data-seconds="1800">30 minutes</button><button data-seconds="3600">1 hour</button>${triggered ? '<button class="next-trigger">Wait for next trigger</button>' : '<button class="tomorrow">Tomorrow morning</button>'}</div>${triggered ? "" : '<div class="fieldrow"><label>Date<input type="date"></label><label>Time<input type="time"></label></div>'}<div class="dialog-actions"><button class="secondary cancel">Cancel</button>${triggered ? "" : '<button class="custom">Choose date/time…</button>'}</div></div>`;
    dialog._snoozeOccurrenceId = occurrenceId;
    dialog.querySelector(".hint").textContent = hint;
    const parts = quickTimeParts("1h", this._hass.config.time_zone);
    const inputs = dialog.querySelectorAll("input"); if (!triggered) { inputs[0].value = parts.date; inputs[1].value = parts.time; }
    dialog.querySelector(".cancel").onclick = () => dialog.close();
    for (const button of dialog.querySelectorAll("[data-seconds]")) button.onclick = () => this._doSnooze(dialog, reminder, { duration_seconds: Number(button.dataset.seconds) });
    if (triggered) dialog.querySelector(".next-trigger").onclick = () => this._doSnooze(dialog, reminder, { wait_for_next_trigger: true });
    else {
      dialog.querySelector(".tomorrow").onclick = () => { const tomorrow = quickTimeParts("tomorrow", this._hass.config.time_zone); this._doSnooze(dialog, reminder, { due: localDateTime(tomorrow.date, tomorrow.time) }); };
      dialog.querySelector(".custom").onclick = () => this._doSnooze(dialog, reminder, { due: localDateTime(inputs[0].value, inputs[1].value) });
    }
    this._showDialog(dialog);
  }

  _doSnooze(dialog, reminder, data) {
    return this._runAction("snooze", {
      reminder_id: reminder.id,
      ...(dialog._snoozeOccurrenceId ? { occurrence_id: dialog._snoozeOccurrenceId } : {}),
      ...data,
    }, dialog);
  }

  async _runAction(command, payload, dialog = null) {
    const generation = this._startupGeneration;
    const session = dialog?._session;
    const pending = this._pendingActions ??= new Set();
    const key = JSON.stringify([command, payload.reminder_id, payload.occurrence_id]);
    if (session?.busy || pending.has(key)) return;
    pending.add(key);
    if (session) session.busy = true;
    const controls = dialog?.querySelectorAll?.("button:not(.cancel)") || [];
    const current = () => generation === this._startupGeneration
      && dialog?._session === session && dialog?.open !== false;
    for (const control of controls) control.disabled = true;
    try {
      await this._call(command, payload);
    } catch (error) {
      if (current()) {
        if (dialog) this._dialogError(dialog, error);
        else this._showError(error);
      }
      return;
    } finally {
      pending.delete(key);
      if (session) session.busy = false;
      for (const control of controls) control.disabled = false;
    }
    if (!current()) return;
    // The change is committed. A failed list refresh must not invite the
    // user to repeat the action, especially a skip or a snooze.
    dialog?.close();
    try { await this._load(); }
    catch (error) { if (generation === this._startupGeneration) this._showError(error); }
  }

  _dialogError(dialog, error) {
    let host = dialog.querySelector(".action-error");
    if (!host) { host = document.createElement("p"); host.className = "action-error"; host.setAttribute("role", "alert"); dialog.querySelector(".dialog").append(host); }
    host.textContent = error?.message || String(error);
  }

  _retryFailed(reminder) {
    return this._runAction("snooze", { reminder_id: reminder.id, due: new Date().toISOString() });
  }

  _acknowledge(reminder, occurrenceId) {
    return this._runAction("acknowledge", { reminder_id: reminder.id, occurrence_id: occurrenceId });
  }

  _complete(reminder, occurrenceId) {
    return this._runAction("complete", { reminder_id: reminder.id, occurrence_id: occurrenceId });
  }

  _externalAction(reminder, occurrenceId, externalActionId) {
    return this._runAction("external_action", {
      reminder_id: reminder.id, occurrence_id: occurrenceId, external_action_id: externalActionId,
    });
  }

  _confirmDelete(reminder) {
    const dialog = this.shadowRoot.querySelector("#dialog");
    dialog.innerHTML = `<div class="dialog"><h2>Delete reminder?</h2><p>${reminder.recurring ? "This removes the whole series and its retained history." : "This reminder will be permanently removed."}</p><div class="dialog-actions"><button class="secondary cancel">Cancel</button><button class="danger confirm">Delete</button></div></div>`;
    dialog.querySelector(".cancel").onclick = () => dialog.close();
    dialog.querySelector(".confirm").onclick = () => this._runAction("delete", { reminder_id: reminder.id }, dialog);
    this._showDialog(dialog);
  }

  _confirmSkip(reminder) {
    const dialog = this.shadowRoot.querySelector("#dialog");
    dialog.innerHTML = `<div class="dialog"><h2>Skip next occurrence?</h2><p>Skip <strong>${this._formatDate(reminder.scheduled_due || reminder.due)}</strong>?</p><p class="hint">The series will continue normally from the following scheduled occurrence.</p><div class="dialog-actions"><button class="secondary cancel">Cancel</button><button class="confirm">Skip next</button></div></div>`;
    dialog.querySelector(".cancel").onclick = () => dialog.close();
    dialog.querySelector(".confirm").onclick = () => this._runAction("skip_next", { reminder_id: reminder.id }, dialog);
    this._showDialog(dialog);
  }

  async _openPreferences(firstRun) {
    const dialog = this.shadowRoot.querySelector("#dialog");
    let target = this._hass.user.id;
    dialog.innerHTML = `<div class="dialog"><h2>${firstRun ? "Set up reminder delivery" : "Reminder preferences"}</h2><p class="hint">Choose how reminders should reach you. Home Assistant notifications are shared across Home Assistant users, so Reminders shows a generic alert there and keeps reminder details inside Reminders. Phone and voice are optional and can include the reminder details.</p><div class="form"><div id="preference-user"></div><div class="checkrow channels"></div><label class="notify-label">Standard phone notifications<span class="hint">Notify entities receive ordinary title and message fields.</span></label><label class="mobile-app-label">Companion App notifications with actions<span class="hint">Registered mobile_app notify services can show Snooze, Done, and Dismiss buttons.</span></label><label class="voice-label">Voice devices<span class="hint">Assist satellites that can announce reminders.</span></label><label><span><input type="checkbox" name="require_acknowledgement"> Keep reminding until dismissed by default</span></label><details><summary>Quiet hours and history</summary><div class="advanced"><label><span><input type="checkbox" name="quiet_enabled"> Enable quiet hours</span></label><label><span><input type="checkbox" name="quiet_hold"> Hold until quiet hours end</span><span class="hint">If any channel is quiet, send the whole reminder later. Leave off to use the fallback channels.</span></label><p class="hint quiet-summary"></p><div class="fieldrow"><label>Start<input type="time" name="quiet_start"></label><label>End<input type="time" name="quiet_end"></label></div><div class="fieldrow"><label>Keep history for days<input type="number" name="retention_days" min="1" max="3650"></label><label>Maximum occurrences<input type="number" name="retention_count" min="10" max="5000"></label></div><label><span><input type="checkbox" name="remove_finished"> Remove finished one-time reminders after the history period</span><span class="hint">Keeps repeating, triggered and externally managed reminders, failed deliveries and any alerts that still need action.</span></label></div></details><div class="quick tests"><button data-test="persistent_notification">Test notification</button><button data-test="phone">Test phone</button><button data-test="voice">Test voice</button><button data-test="all">Test configured delivery</button></div><div class="test-result hint" role="status"></div></div><div class="dialog-actions"><button class="secondary cancel">${firstRun ? "Use defaults" : "Cancel"}</button><button class="save">Save preferences</button></div></div>`;
    if (this._hass.user.is_admin && !firstRun) {
      const label = document.createElement("label"); label.textContent = "Preferences for";
      const select = this._userSelect(target); label.append(select); dialog.querySelector("#preference-user").append(label);
      select.onchange = () => load(select.value);
    }
    const preferenceSession = Symbol();
    dialog._preferencesSession = preferenceSession;
    dialog.addEventListener?.("close", () => {
      if (!dialog.open && dialog._preferencesSession === preferenceSession) {
        dialog._preferencesSession = undefined;
        dialog._preferencesOwner = null;
        dialog._deliveryTest = undefined;
      }
    }, { once: true });
    let preferenceRequest = 0;
    const load = async (userId) => {
      target = userId;
      const request = ++preferenceRequest;
      dialog._preferencesOwner = null;
      dialog._originalPreferences = null;
      dialog._deliveryTest = undefined;
      dialog.querySelector(".test-result").textContent = "";
      dialog.querySelector(".action-error")?.remove?.();
      const fields = dialog.querySelectorAll(".form > :not(#preference-user):not(.test-result)");
      for (const field of fields) field.classList.add("preferences-pending");
      if (firstRun) dialog.querySelector(".cancel").disabled = true;
      for (const button of dialog.querySelectorAll(".save,[data-test]")) button.disabled = true;
      try {
        const prefs = (await this._call("get_preferences", { user_id: userId })).preferences;
        if (request !== preferenceRequest || dialog._preferencesSession !== preferenceSession || !dialog.open) return;
        this._populatePreferences(dialog, prefs);
        dialog._originalPreferences = prefs;
        dialog._preferencesOwner = userId;
        for (const field of fields) field.classList.remove("preferences-pending");
        if (firstRun) dialog.querySelector(".cancel").disabled = false;
        for (const button of dialog.querySelectorAll(".save,[data-test]")) button.disabled = false;
      } catch (error) { if (request === preferenceRequest && dialog._preferencesSession === preferenceSession && dialog.open) this._dialogError(dialog, error); }
    };
    dialog.querySelector(".cancel").onclick = async () => {
      if (!firstRun || await this._savePreferences(dialog, target, true)) dialog.close();
    };
    dialog.querySelector(".save").onclick = async () => {
      if (await this._savePreferences(dialog, target)) dialog.close();
    };
    for (const button of dialog.querySelectorAll("[data-test]")) button.onclick = () => this._testDelivery(dialog, target, button.dataset.test);
    if (!this._hass.user?.is_admin) dialog.querySelector(".mobile-app-label")?.classList.add("hidden");
    this._showDialog(dialog, preferenceSession);
    await load(target);
  }

  _populatePreferences(dialog, prefs) {
    const channels = dialog.querySelector(".channels"); channels.replaceChildren();
    for (const [value, text] of CHANNELS) {
      const label = document.createElement("label"); const input = document.createElement("input");
      input.type = "checkbox"; input.value = value; input.checked = prefs.default_delivery_policy.channels.includes(value); label.append(input, text); channels.append(label);
    }
    for (const [selector, domain, selected] of [[".notify-label", "notify", prefs.default_delivery_policy.notify_targets], [".voice-label", "assist_satellite", prefs.default_delivery_policy.voice_targets]]) {
      const old = dialog.querySelector(`${selector} select`); if (old) old.remove();
      dialog.querySelector(selector).append(this._entitySelect(domain, selected));
    }
    const mobileLabel = dialog.querySelector(".mobile-app-label");
    if (mobileLabel && this._hass.user?.is_admin) {
      const oldMobile = mobileLabel.querySelector("select"); if (oldMobile) oldMobile.remove();
      mobileLabel.append(this._mobileAppServiceSelect(prefs.default_delivery_policy.mobile_app_services || []));
    }
    dialog.querySelector("[name=require_acknowledgement]").checked = prefs.require_acknowledgement;
    dialog.querySelector("[name=quiet_enabled]").checked = prefs.quiet_hours_enabled;
    dialog.querySelector("[name=quiet_hold]").checked = Boolean(prefs.quiet_hours_hold);
    const describe = (keys) => keys.map((key) => ({
      phone: "phone", voice: "voice", persistent_notification: "Home Assistant alerts",
    })[key] || key).join(", ") || "none";
    dialog.querySelector(".quiet-summary").textContent =
      `Quiet channels: ${describe(prefs.quiet_hours_channels || ["voice"])}. `
      + `Fallback: ${describe(prefs.quiet_hours_fallback_channels || ["persistent_notification"])}. `
      + "Change these channels with the set_user_preferences action.";
    dialog.querySelector("[name=quiet_start]").value = prefs.quiet_hours_start;
    dialog.querySelector("[name=quiet_end]").value = prefs.quiet_hours_end;
    dialog.querySelector("[name=retention_days]").value = prefs.history_retention_days;
    dialog.querySelector("[name=retention_count]").value = prefs.history_max_occurrences;
    dialog.querySelector("[name=remove_finished]").checked = Boolean(prefs.remove_finished_one_time);
  }

  _preferencesPayload(dialog, target) {
    return {
      user_id: target,
      channels: [...dialog.querySelectorAll(".channels input:checked")].map((input) => input.value),
      notify_targets: this._selected(dialog.querySelector(".notify-label select")),
      mobile_app_services: this._hass?.user?.is_admin ? this._selected(dialog.querySelector(".mobile-app-label select")) : [],
      voice_targets: this._selected(dialog.querySelector(".voice-label select")),
      require_acknowledgement: dialog.querySelector("[name=require_acknowledgement]").checked,
      configured: true,
      quiet_hours_enabled: dialog.querySelector("[name=quiet_enabled]").checked,
      quiet_hours_hold: dialog.querySelector("[name=quiet_hold]").checked,
      quiet_hours_start: dialog.querySelector("[name=quiet_start]").value,
      quiet_hours_end: dialog.querySelector("[name=quiet_end]").value,
      history_retention_days: Number(dialog.querySelector("[name=retention_days]").value),
      history_max_occurrences: Number(dialog.querySelector("[name=retention_count]").value),
      remove_finished_one_time: dialog.querySelector("[name=remove_finished]").checked,
    };
  }

  async _savePreferences(dialog, target, useDefaults = false) {
    const session = dialog._preferencesSession;
    if (!session || dialog._preferencesOwner !== target || dialog._preferencesSaving === session) return false;
    const original = dialog._originalPreferences;
    const current = () => dialog.open !== false && dialog._preferencesSession === session
      && dialog._preferencesOwner === target;
    dialog._preferencesSaving = session;
    const controls = dialog.querySelectorAll?.("#preference-user select, .save, .cancel, [data-test]") || [];
    for (const control of controls) control.disabled = true;
    dialog._deliveryTest = undefined;
    try {
      const payload = useDefaults
        ? { user_id: target, ...original.default_delivery_policy, configured: true }
        : this._preferencesPayload(dialog, target);
      if (!useDefaults && original) {
        const shorter = payload.history_retention_days < original.history_retention_days;
        const removeFinished = payload.remove_finished_one_time && (!original.remove_finished_one_time || shorter);
        const reduceHistory = shorter || payload.history_max_occurrences < original.history_max_occurrences;
        const warning = removeFinished
          ? "Saving can permanently remove finished one-time reminders and older history now and in the future. Continue?"
          : "Reducing history limits can permanently remove older occurrences when you save. Continue?";
        if ((removeFinished || reduceHistory) && !globalThis.confirm(warning)) return false;
      }
      const result = await this._call("set_preferences", payload);
      if (!current()) return false;
      if (target === this._hass.user.id) this._preferences = result.preferences;
      return true;
    } catch (error) {
      if (!current()) return false;
      const host = dialog.querySelector(".test-result");
      if (host) { host.className = "test-result hint"; host.textContent = error.message || String(error); }
      else this._showError(error);
      return false;
    } finally {
      if (dialog._preferencesSaving === session) {
        dialog._preferencesSaving = undefined;
        for (const control of controls) control.disabled = false;
      }
    }
  }

  async _testDelivery(dialog, target, channel) {
    if (dialog._preferencesOwner !== target) return;
    const request = Symbol();
    dialog._deliveryTest = request;
    const current = () => dialog._deliveryTest === request && dialog._preferencesOwner === target;
    const values = this._preferencesPayload(dialog, target);
    const payload = {
      user_id: target,
      channels: channel === "all" ? values.channels : [channel],
      notify_targets: values.notify_targets,
      mobile_app_services: values.mobile_app_services,
      voice_targets: values.voice_targets,
    };
    const resultHost = dialog.querySelector(".test-result"); resultHost.textContent = "Sending test...";
    try {
      const result = await this._call("test_delivery", payload);
      if (!current()) return;
      const succeeded = result.succeeded_channels || [];
      const failed = result.failed_channels || [];
      resultHost.className = failed.length ? "test-result hint" : "test-result success";
      resultHost.textContent = [
        succeeded.length ? `Succeeded: ${succeeded.join(", ")}` : "",
        failed.length ? `Failed: ${failed.join(", ")}` : "",
        ...(result.errors || []).slice(0, 5),
        !succeeded.length && !failed.length ? "No delivery channels were attempted." : "",
      ].filter(Boolean).join(" · ");
    } catch (error) {
      if (!current()) return;
      resultHost.className = "test-result hint";
      resultHost.textContent = error.message || String(error);
    }
  }

  _userSelect(selected) {
    const select = document.createElement("select");
    for (const user of this._users) select.add(new Option(user.name, user.id, false, user.id === selected));
    return select;
  }

  _entitySelect(domain, selected = []) {
    const select = document.createElement("select"); select.multiple = true;
    for (const [id, state] of Object.entries(this._hass.states || {}).filter(([id]) => id.startsWith(`${domain}.`))) select.add(new Option(state.attributes.friendly_name || id, id, false, selected.includes(id)));
    for (const id of selected) {
      if (![...select.options].some((option) => option.value === id)) {
        select.add(new Option(`${id} (currently unavailable)`, id, true, true));
      }
    }
    return select;
  }

  _mobileAppServiceSelect(selected = []) {
    const select = document.createElement("select"); select.multiple = true;
    const services = Object.keys(this._hass.services?.notify || {})
      .filter((service) => service.startsWith("mobile_app_"))
      .map((service) => `notify.${service}`);
    for (const service of new Set([...services, ...selected])) {
      const label = service.replace("notify.mobile_app_", "").replaceAll("_", " ");
      select.add(new Option(label || service, service, false, selected.includes(service)));
    }
    return select;
  }

  _setupEntityPicker(form, field, domains, selected = "", onChange = null) {
    const host = form.querySelector(`[data-picker=${field}]`);
    const input = form.elements[field];
    input.value = selected || "";
    const changed = (value) => {
      input.value = value || "";
      if (onChange) onChange(input.value);
    };
    if (customElements.get("ha-entity-picker")) {
      const picker = document.createElement("ha-entity-picker");
      picker.hass = this._hass;
      picker.value = input.value;
      if (domains) picker.includeDomains = domains;
      picker.addEventListener("value-changed", (event) => changed(event.detail?.value ?? event.target.value));
      host.replaceChildren(picker);
      return;
    }
    const select = document.createElement("select");
    this._populateEntitySelect(select, domains, input.value);
    select.addEventListener("change", () => changed(select.value));
    host.replaceChildren(select);
  }

  _syncStateMetadata(form, entityId) {
    const list = form.querySelector("#state-options");
    list.replaceChildren();
    const stateObj = this._hass.states?.[entityId];
    for (const value of suggestedStates(this._hass.states, entityId)) {
      const option = document.createElement("option");
      option.value = value;
      try { option.label = this._hass.formatEntityState?.(stateObj, value) || value; }
      catch { option.label = value; }
      list.append(option);
    }
    this._syncAttributeOptions(form, "state-attribute-options", entityId);
  }

  _syncAttributeOptions(form, listId, entityId) {
    const list = form.querySelector(`#${listId}`);
    list.replaceChildren();
    for (const attribute of Object.keys(this._hass.states?.[entityId]?.attributes || {}).sort()) {
      const option = document.createElement("option");
      option.value = attribute;
      list.append(option);
    }
  }

  _populateEntitySelect(select, domains = null, selected = "") {
    select.replaceChildren(new Option("Select an entity", ""));
    for (const [id, state] of Object.entries(this._hass.states || {})) {
      const domain = id.split(".")[0];
      if (domains && !domains.includes(domain)) continue;
      select.add(new Option(state.attributes.friendly_name || id, id, false, id === selected));
    }
    select.value = selected || "";
  }

  _localDateTimeValue(value) {
    if (!value) return "";
    const parts = zonedInputParts(value, this._hass.config.time_zone);
    return `${parts.date}T${parts.time}`;
  }

  _duration(seconds) {
    if (seconds % 86400 === 0) return `${seconds / 86400}d`;
    if (seconds % 3600 === 0) return `${seconds / 3600}h`;
    if (seconds % 60 === 0) return `${seconds / 60}m`;
    return `${seconds}s`;
  }

  _selected(select) { return select ? [...select.selectedOptions].map((option) => option.value) : []; }
  _capitalize(value) { return value[0].toUpperCase() + value.slice(1); }
  _formatDate(value) {
    try { return new Intl.DateTimeFormat(this._hass.locale?.language, { dateStyle: "medium", timeStyle: "short", timeZone: this._hass.config.time_zone }).format(new Date(value)); }
    catch { return value; }
  }
  _showError(error) {
    const host = this.shadowRoot?.querySelector("#error"); if (!host) return;
    host.textContent = error?.message || String(error); host.classList.add("show"); host.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
  _clearError() { const host = this.shadowRoot?.querySelector("#error"); if (host) { host.textContent = ""; host.classList.remove("show"); } }
}

if (!customElements.get("reminders-management-panel")) customElements.define("reminders-management-panel", RemindersManagementPanel);
