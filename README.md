# Reminders for Home Assistant

Reminders adds a dedicated reminder system to Home Assistant.

Create simple one-off reminders in a few clicks, or build recurring and context-aware reminders that can notify you in Home Assistant, on your phone, or through Assist speakers.

Reminders survive Home Assistant restarts, support multiple Home Assistant users, and include searchable history, quiet hours, snoozing, dismissal, optional task completion, triggered reminders, and automation/LLM support.

For most users, getting started is simply:

**Title → When → Save**

## Highlights

- Create one-time reminders with a simple **Title → When → Save** flow
- Quick choices for **10 minutes**, **30 minutes**, **1 hour**, **later today**, and **tomorrow morning**
- Daily, weekly, monthly, and yearly repeating reminders
- Reminders through:
  - Home Assistant persistent notifications (generic alert; reminder details stay inside Reminders)
  - phone notifications
  - Assist satellites
- Optional **Snooze**, **Dismiss**, and **Done**
- Quiet hours for voice reminders
- Triggered reminders that wait for something to happen instead of a date/time
- Context-aware reminders such as:
  - “Remind me after 18:00 when I get home”
  - “Remind me at 21:00 unless Home Assistant detects that I already did it”
- Optional repeated reminders if something still needs attention
- Searchable reminder history
- Multiple Home Assistant users with separate reminders and preferences
- Friendly Home Assistant entity/user names in the panel
- Everything needed for normal use is available from the Reminders panel — YAML is optional
- Automation actions and optional conversation/LLM tools for advanced use
- Stable integration-facing upsert/reconciliation APIs for reminders owned by other integrations

Reminders does not create a Home Assistant entity or automation for every reminder, and it does not rely on polling.

## Requirements

- Home Assistant **2026.7 or newer**
- HACS is recommended for installation

## Installation

### Install with HACS

Because Reminders is installed as a custom HACS repository, you first need to add this repository to HACS.

1. Open **HACS** in Home Assistant.
2. Open the menu in the top-right corner and choose **Custom repositories**.
3. Paste:

   ```text
   https://github.com/conorod1992/reminders-ha
   ```

4. Choose **Integration** as the repository type/category.
5. Select **Add**.
6. Find **Reminders** in HACS.
7. Select **Download**.
8. Restart Home Assistant when prompted.

### Add Reminders to Home Assistant

Installing through HACS puts the integration files on your Home Assistant system. You still need to add the integration itself.

1. Go to **Settings → Devices & services**.
2. Select **Add integration**.
3. Search for **Reminders**.
4. Complete the one-step setup.
5. Open **Reminders** from the Home Assistant sidebar.

### Publishing a HACS release (maintainers)

Use **Actions → Publish HACS release → Run workflow** on `main`, entering the next stable version (for example, `2.8.2`, without `v`). This is a **manual** publication workflow: merging ordinary PRs does not release automatically.

The workflow rejects invalid/non-increasing versions and existing tags, updates `custom_components/reminders/manifest.json`, runs Python type/lint/tests and frontend checks, then fast-forward pushes the version commit to `main`, creates an annotated `vX.Y.Z` tag and publishes a GitHub Release with generated notes. HACS reads the GitHub release tag and its source archive, together with the integration manifest's matching version. `hacs.json` specifies only compatibility metadata and must not be updated for each release.

Release publishing requires Actions write permissions and permission to push to `main` under the repository's branch rules. If branch protection blocks the push, the workflow stops before tagging or publishing; update the manifest through an approved PR and publish the corresponding tag/release separately. If a later tag or release step fails *after* the version commit was pushed, do **not** bump the version again just to retry: inspect the commit/tag and finish the same version manually.

### Manual installation

If you prefer not to use HACS:

1. Copy `custom_components/reminders` into your Home Assistant `custom_components` directory.
2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration**.
4. Search for **Reminders** and complete setup.

## Quick start

To create your first reminder:

1. Open **Reminders** from the Home Assistant sidebar.
2. Select **Add reminder**.
3. Enter a title, for example **Put the bins out**.
4. Choose a quick time or select a date and time.
5. Select **Save**.

That is enough for a normal one-time reminder.

More options such as recurrence, custom delivery, automatic completion, repeated reminders, and recipient selection are available under **Advanced options**.

## First-run setup and delivery preferences

The first time you open Reminders, a setup dialog helps configure how reminders should reach you.

You can configure:

- Home Assistant persistent notifications
- phone notification targets
- Assist satellite voice targets
- whether reminders should normally stay active until dismissed

Home Assistant persistent notifications are the simple zero-configuration default. Home Assistant exposes persistent notifications as a shared collection to all Home Assistant users, so Reminders deliberately sends only a generic **Reminder due** alert through this channel and keeps the reminder title and message inside the permission-filtered Reminders UI/API. Another Home Assistant user can dismiss that shared generic alert, but doing so does not dismiss, complete, or otherwise change the reminder itself.

Use phone or voice delivery when you want the delivered notification itself to contain the reminder details. Phone and voice delivery are optional and can be skipped.

Entity choices use friendly Home Assistant names, so you do not need to type entity IDs into the panel.

Choose **Use defaults** to keep the original settings and discard unsaved setup changes. **Save preferences** applies the form. A failed save keeps the dialog open for retry.

Administrators always see the first-run setup for their own account. Managing another user's preferences is done separately from **Preferences**.

### Test your delivery settings

Preferences includes separate controls for:

- **Test notification**
- **Test phone**
- **Test voice**
- **Test configured delivery**

Tests use the targets currently selected in the form, even before you press Save.

A test sends:

> This is a test reminder from Home Assistant.

It does not create a reminder or history entry.

## Creating and managing reminders

The normal Add reminder form keeps the common options simple:

- title
- quick time choices
- exact date
- exact time

More advanced settings are placed under **Advanced options**.

These include:

- message/notes
- recurrence
- recipient
- custom delivery methods
- dismissal requirements
- optional manual completion
- quiet-hours override
- context-aware delivery
- automatic completion
- repeated reminders/escalation

Quick time choices simply fill in the normal date/time fields. You can still edit either before saving. **Later today** becomes unavailable late at night when no suitable time remains today, rather than selecting a time in the past.

The editor warns before discarding unsaved fields or Home Assistant-native rules, and changing a recurring schedule is explained before saving. Save requests are guarded against accidental double-submission. On a small screen or keyboard, dialog controls remain accessible and the focused control is restored after closing a dialog.

### Reminder actions

Depending on the reminder's settings, a reminder can offer:

- **Edit**
- **Duplicate**
- **Snooze**
- **Done**
- **Dismiss**
- **Delete**

Recurring reminders can additionally be paused, resumed, or have their next occurrence skipped.

**Done** appears only when manual completion is enabled.

**Dismiss** appears when that delivered reminder needs acknowledgement.

## Dismiss and Done

Dismiss and Done have different meanings.

- **Dismiss** means: “Stop reminding me about this occurrence.”
- **Done** means: “I completed the task.”

Not every reminder needs dismissal tracking.

Each user can choose whether reminders should normally stay active until dismissed. Individual reminders can override that default.

For recurring reminders, dismissing or completing one occurrence does not stop the series. The next scheduled occurrence continues normally.

### Technical YAML values

When using YAML/actions, dismissal behaviour is represented by:

- `default` — use the reminder owner's current preference
- `required` — this occurrence must be dismissed
- `not_required` — this reminder never requires dismissal

Manual task completion is enabled with:

```yaml
allow_manual_completion: true
```

The internal storage terms `awaiting_acknowledgement` and `acknowledged` are retained for compatibility, but the UI presents these as **awaiting dismissal** and **dismissed**.

## Duplicate reminders

Duplicating a reminder opens a new unsaved form.

For a one-time reminder:

- the title and other editable settings are copied
- the due time is deliberately left blank so you choose a new time

For a recurring reminder:

- the recurrence rule is copied
- the duplicate becomes a new independent series when saved

History, previous delivery state, acknowledgement state, and internal IDs are never copied.

## Search and views

Search looks through reminder titles and messages.

The panel has four primary views:

- **Needs attention** — reminders that currently require action or have a problem
- **Upcoming** — scheduled reminders, including those already due but still waiting for delivery conditions; waiting reminders have their own section and any genuinely overdue items are identified separately
- **All reminders** — the complete current reminder list
- **History** — resolved/delivered occurrence history

Under **All reminders**, the **Show** filter can narrow the list to:

- all reminder types
- recurring reminders
- triggered reminders
- failed reminders
- expired reminders

History is loaded in pages, with **Load more** available when additional rows exist.

These views update automatically as reminders change.

Administrators can explicitly filter by reminder owner using friendly Home Assistant display names.

## Reminder history

Each delivered or attempted reminder occurrence can record:

- original scheduled time
- current due time
- whether it was snoozed
- when it was delivered
- which delivery methods succeeded
- which delivery methods failed
- which channels were suppressed by quiet hours
- safe provider error types
- whether dismissal was required
- dismissal/completion time
- final outcome

History is stored by the integration itself. It does not create Recorder rows or one Home Assistant entity per occurrence.

### History retention

Default retention is:

- **90 days**
- **250 occurrences per reminder**

In Preferences, choose a whole number from 1 to 3,650 days and from 10 to 5,000 occurrences per reminder.

Pending deliveries, context waits, snoozes, in-flight attempts and occurrences still awaiting dismissal, manual completion or an external action are protected. They can exceed the count limit until resolved. A late completion or dismissal ages from the time of that action.

History hides expired entries on read. Reminders prunes saved history at startup, on affected writes and on the first write after a day has passed since the last full check. Reducing either limit can immediately remove older entries. A reminder keeps its identity and original schedule when its last resolved row expires.

Deleting a reminder also deletes its stored history.

**Remove finished one-time reminders after the history period** is off by default. Enable it in **Preferences → Quiet hours and history** or set `remove_finished_one_time: true` using `reminders.set_user_preferences`. Only local one-time reminders are eligible. The period starts from the most recent edit, delivery or resolution. A scheduled cleanup runs even without new edits. Turning it on or shortening the history period can permanently remove older reminders right away. Repeating, triggered, externally managed and failed reminders stay available, as do outstanding actions.

The preferences action updates only the fields you send. For example, `quiet_hours_enabled: false` works on its own. Supply an empty list to clear an individual destination list. Each enabled phone or voice channel still needs an appropriate target.

### Optional household summary

The **Reminders next due** sensor is disabled by default. Enable it in **Settings → Devices & services → Entities** if you want to use it in a dashboard or automation. Its timestamp is the earliest scheduled send across all owners, including snoozes and follow-ups. The state is unknown when no send is scheduled. Maintenance timers, expiry and triggers still waiting for a match do not supply a date.

The `attention_count` attribute counts reminders in **Needs attention**, once per reminder. The sensor omits titles, messages, owners, IDs, destinations and trigger details. **Everyone with access to the sensor can see household timing and counts.** Home Assistant can record those values when the entity is enabled.

## Delivery methods

A reminder can use your current delivery defaults or its own custom delivery settings.

Supported methods are:

### Home Assistant notification

Uses Home Assistant persistent notifications. For repeated alerts that require no action, only the most recent successful Home Assistant alert stays visible. Reminders keeps individual alerts that still need a response. A failed send to Home Assistant does not replace the previous successful alert.

Technical channel name:

```text
persistent_notification
```

### Phone

Uses Home Assistant Notify entities and/or explicitly selected Companion App notification services.

Technical channel name:

```text
phone
```

### Voice

Uses Assist satellites through `assist_satellite.announce`.

Technical channel name:

```text
voice
```

## Quiet hours

Quiet hours are configured separately for each Home Assistant user.

The default quiet-hours window is:

**23:00–07:00**

It is disabled until you choose to enable it.

By default, quiet hours:

- suppress voice announcements
- allow phone notifications to continue
- allow persistent notifications to continue
- add a persistent notification as a fallback when a selected voice reminder is suppressed

With the default behavior, the reminder remains due at its scheduled time. History records which channels were suppressed.

For a later announcement, enable **Hold until quiet hours end** in Preferences or set `quiet_hours_hold: true` in `reminders.set_user_preferences`. If any selected channel is quiet, the entire notification waits until the end of the window. This avoids duplicate alerts on the other channels. Fallback channels are unused for that send. The start and end must differ.

A held alert survives a restart and does not use a repeat attempt while waiting. The original recurring schedule stays anchored. A trigger’s expiry still applies. A delivery condition that already released an occurrence does not have to fire again. Changing the window recalculates held times in Home Assistant’s time zone, including daylight-saving transitions.

Urgent reminders can optionally bypass quiet hours.

Preferences shows the quiet and fallback channels. Use `reminders.set_user_preferences` to change `quiet_hours_channels` or `quiet_hours_fallback_channels`. Omitting either list keeps the user's existing setting. An explicit empty fallback list disables fallback delivery.

## Repeating reminders

Repeating reminders stay tied to the date and time you originally choose.

Snoozing a reminder or receiving it late does not gradually shift future occurrences.

After delivery, **Snooze** repeats the notification you just received and keeps the next scheduled date. This also applies when a late retry arrives after a newer scheduled date. When several alerts are waiting, use the buttons beside a specific date or supply its `occurrence_id` to `reminders.snooze` or `reminders.complete`. **Done now** explicitly selects the upcoming task.

Use **Restore original time** to undo a snooze on the current scheduled reminder. If that time has passed, the normal overdue rules apply. To do the same with `reminders.update`, set `restore_schedule: true` without other schedule fields. Sending the same schedule again still preserves a snooze.

To switch between one time and repeating, edit **Repeat this reminder**. Resume a paused series first. Change externally managed schedules at their source. In `reminders.update`, use `repeat_schedule: true` with `first_reminder` and `frequency`, or `repeat_schedule: false` with `due`. The reminder keeps its history.

Supported patterns include:

- every day
- every N days
- selected weekdays
- every N weeks
- a particular calendar day each month
- first through fifth weekday of a month
- last chosen weekday of a month
- last calendar day of a month
- yearly reminders
- optional end date
- optional maximum number of occurrences

The panel includes:

- Weekdays preset
- Weekends preset
- plain-English recurrence summaries
- preview of upcoming occurrences

### Examples

You can create patterns such as:

- every weekday at 08:00
- every second Tuesday
- the first Monday of every month
- the last Friday of every month
- the last day of every month
- every year on 1 December

### Month-end behaviour

A reminder set for the 31st stays a reminder for the 31st.

Months without a 31st are skipped rather than silently moving the reminder to the 30th or last day of the month.

Use the explicit **last day of the month** option if that is the behaviour you want.

A yearly reminder for 29 February similarly runs only in leap years.

### Missed occurrences

If Home Assistant is offline and multiple repeating occurrences pass, Reminders does not create a large backlog.

At most one representative overdue occurrence is delivered, then the recurrence advances directly to the next future scheduled occurrence.

Skipping a reminder after a long snooze or wait also advances to the next future date on the original schedule. If the series has ended, it stays finished.

## Smarter reminders

Advanced options allow Home Assistant state or events to affect when a reminder is delivered or when it should be considered completed.

Three useful concepts are:

### Deliver when

Wait until a condition is suitable before sending the reminder.

Example:

> Remind me to take the parcel to the car after 18:00, but only when I am home.

The due time becomes the earliest point at which the reminder can be delivered.

If the condition is not yet suitable, the reminder waits rather than becoming overdue.

With **Stop waiting after**, the delivery window closes at the specified deadline, even if Home Assistant was offline or the condition is removed at that time. Snoozing a waiting occurrence starts a fresh window at the snoozed time. Its original recurring schedule stays in place.

### Complete when

Automatically resolve a reminder if Home Assistant detects that you already did the task.

Example:

> Remind me to brush my teeth at 22:30 unless brushing has already been detected.

Before delivery, automatic completion cancels that occurrence.

For repeating reminders, **Complete when** can complete the next scheduled occurrence up to one hour early. During the hour after a delivery, it can record that task as completed even without required dismissal. This includes the final date of a series. A late snooze counts from when it actually arrived. An outstanding dismissal or snoozed retry can still be resolved later. A repeated event immediately after completing or dismissing a task cannot complete the next scheduled date.

**Complete when** stays active for a snoozed notification, including when a newer date has already been completed. Resolving the older notification leaves the newer date alone.

### Repeated reminders / escalation

A reminder can optionally notify you again while it is still waiting for acknowledgement.

For example:

> Remind me about the back door, then remind me again every hour up to three times if I have not dismissed it.

Repeated reminders are opt-in.

### YAML examples

You do not need YAML for normal panel use. These examples are for automations, scripts, or advanced configuration.

#### Deliver when

```yaml
action: reminders.create
data:
  title: Take the parcel to the car
  due: "2026-08-12 18:00:00"
  deliver_when:
    type: state
    entity_id: person.conor
    to: home
```

#### Complete when

```yaml
action: reminders.create
data:
  title: Brush teeth
  due: "2026-08-12 22:30:00"
  acknowledgement_policy: required
  complete_when:
    type: event
    event_type: personal_activity_event
    event_data:
      type: brushing_started
```

#### Repeated reminders

```yaml
action: reminders.create
data:
  title: Check the back door
  due: "2026-08-12 23:00:00"
  acknowledgement_policy: required
  escalation:
    initial_delay_minutes: 30
    repeat_minutes: 60
    max_attempts: 3
```

`max_attempts` counts only the repeated reminders, not the original delivery.

## Triggered reminders

Triggered reminders wait for something to happen instead of a date/time.

Choose **When something happens** in the Add reminder form, select a trigger type, and fill in the fields shown.

Examples include:

- remind me when I arrive at a location
- remind me when a sensor changes state
- remind me when a numeric value drops below a threshold
- remind me when a Home Assistant event fires

Triggered reminders use the same:

- notification methods
- quiet hours
- snooze behaviour
- dismissal/completion options
- ownership rules
- history

### Supported trigger types

| Trigger type | What it means |
| --- | --- |
| State | An entity changes to/from a value |
| Numeric state | A number goes above or below a threshold |
| Zone | A person/entity enters or leaves a Home Assistant zone |
| Event | A Home Assistant event fires |
| Named trigger | Another automation/integration tells Reminders something happened |

### Trigger examples

#### State

```yaml
type: state
entity_id: sensor.work_status
to: Finished for today
```

#### Numeric state

```yaml
type: numeric_state
entity_id: sensor.printer_toner
below: 10
```

#### Zone

```yaml
type: zone
entity_id: person.conor
zone_entity_id: zone.woodies_carlow
event: enter
```

#### Event

```yaml
type: event
event_type: jarvis_opportunity
event_data:
  type: printing_started
```

#### Named trigger

```yaml
type: named
trigger_id: quiet_time_after_work
```

State triggers fire on an actual state change.

Numeric triggers fire when the value crosses into the requested range rather than on every update while it remains there.

Zone triggers use Home Assistant's normal zone/location handling.

For built-in state and numeric triggers, reconnecting from a missing, `unknown` or `unavailable` state does not count as a transition. A numeric threshold requires two valid readings. If a **Deliver when** condition is already true at the due time, its minimum duration starts then. A device going offline interrupts the duration. Home Assistant automation triggers follow Home Assistant’s own rules.

### Already-matching behaviour

By default, creating or restoring a reminder while its state/numeric/zone condition is already true does **not** immediately fire the reminder.

This prevents a Home Assistant restart from accidentally becoming a trigger.

Advanced options can enable already-matching behaviour when that is what you want.

Technical field:

```yaml
fire_if_already_matching: true
```

### Repeat policies

Triggered reminders support:

- `once`
- `every_trigger`
- `rearm_after_acknowledgement`

`once` is the default.

For `every_trigger`, `while_awaiting_acknowledgement` controls whether a new trigger is skipped while an older occurrence still needs dismissal or whether a new occurrence may be delivered.

Cooldown, start availability, expiry, duration matching, and already-matching behaviour are available under Advanced options.

A timed snooze after a trigger delivery repeats the alert without another event. Choose **Wait for next trigger** to re-arm it instead. Before the first delivery, a timed snooze silences trigger matches until that time. Choose a time before the trigger expires. Reminders rejects a later snooze and keeps the alert available for dismissal. A trigger’s expiry ends new activations and outstanding timed snoozes. You can still dismiss a notification delivered before expiry.

## Triggered reminder actions

### Zone example

```yaml
action: reminders.create_triggered
data:
  title: Get sealant
  trigger:
    type: zone
    entity_id: person.conor
    zone_entity_id: zone.woodies_carlow
    event: enter
  repeat_policy: once
  fire_if_already_matching: false
```

### State example

```yaml
action: reminders.create_triggered
data:
  title: Review tomorrow's schedule
  trigger:
    type: state
    entity_id: sensor.work_status
    to: Finished for today
  repeat_policy: every_trigger
  cooldown_seconds: 21600
```

### Named trigger example

```yaml
action: reminders.create_triggered
data:
  title: Check the printer toner
  trigger:
    type: named
    trigger_id: printing_started
  repeat_policy: rearm_after_acknowledgement
  acknowledgement_policy: required
```

Use `reminders.fire_trigger` with a response variable to collect the result.

```yaml
action: reminders.fire_trigger
response_variable: trigger_result
data:
  trigger_id: printing_started
```

## Named triggers

Named triggers allow another automation, integration, voice assistant, or decision system to tell Reminders that something has happened.

They are useful when the logic is more complex than Reminders' built-in state, numeric-state, zone, or event triggers.

An automation can bridge an unsupported condition into Reminders. A system-triggered automation has no signed-in user, so replace `YOUR_HOME_ASSISTANT_USER_ID` with the reminder owner's ID.

```yaml
alias: Reminder Trigger - Printing Started
triggers:
  - trigger: state
    entity_id: sensor.hp_printer_status
    to: printing
actions:
  - action: reminders.fire_trigger
    response_variable: trigger_result
    data:
      user_id: "YOUR_HOME_ASSISTANT_USER_ID"
      trigger_id: printing_started
```

That automation is only needed for the named trigger.

State, numeric-state, zone, and event reminders are listened for directly by Reminders.

Named-trigger IDs are normalized to lowercase and may contain:

- letters
- numbers
- underscores
- dots
- hyphens

## Companion App notification actions

Explicitly selected Home Assistant Companion App `notify.mobile_app_*` services can include reminder buttons.

Depending on the reminder, these may include:

- **Done**
- **Dismiss**
- snooze actions

Generic Notify entities receive the standard notification title/message only.

If a selected Companion App service rejects the action payload, Reminders retries that same service once as a normal notification without buttons.

After dismissal, completion, snooze, transfer or deletion, Reminders asks the original Companion App services to clear the matching notification. It tracks only services that accepted a tagged alert. It checks the original owner’s permission again before sending the clear request. Generic notify entities and plain-text fallbacks have no removable tag. If a clear request fails in Home Assistant, Reminders retries after 5, 10 and 20 minutes. Later edits or a reload can retry outstanding requests. Clearing depends on device connectivity and Companion App support.

No Home Assistant automation is required to handle these actions.

Opening a supported Companion App notification navigates directly to the linked reminder using an authorized Reminders WebSocket lookup. If the reminder has been deleted or the user does not have access, its private details are not shown.

## Multiple Home Assistant users

Each Home Assistant user has their own:

- reminders
- reminder history
- delivery preferences
- quiet hours

Normal users can access only their own data.

Administrators can explicitly manage another user's reminders or preferences when needed.

Friendly names are used in the panel, but ownership is enforced using Home Assistant's internal user IDs in the backend.

## Home Assistant actions

You do **not** need actions or YAML to use Reminders.

Everything needed for ordinary reminder creation and management is available from the Reminders panel.

Actions are useful when automations, scripts, or other integrations need to create or manage reminders.

For actions that select an owner, provide `user_id` when Home Assistant runs the action without a signed-in user. Scripts and automations must supply `response_variable` for `get`, `list`, `fire_trigger`, `test_delivery`, `upsert`, and `reconcile_source`.

All public actions include Home Assistant action metadata so they are discoverable from the action editor.

### Reminder CRUD and lifecycle

- `reminders.create`
- `reminders.create_recurring`
- `reminders.create_triggered`
- `reminders.get`
- `reminders.list`
- `reminders.update`
- `reminders.delete`
- `reminders.snooze`
- `reminders.acknowledge`
- `reminders.complete`

### Recurring-series controls

- `reminders.pause`
- `reminders.resume`
- `reminders.skip_next`

### Preferences, delivery, and triggers

- `reminders.set_user_preferences`
- `reminders.test_delivery`
- `reminders.fire_trigger`

### Integration-facing actions

- `reminders.set_native_rules`
- `reminders.upsert`
- `reminders.reconcile_source`
- `reminders.external_action`

An authenticated action normally operates on the user who called it.

A system action without a user context must explicitly provide a valid `user_id`.

### Create a one-time reminder

```yaml
action: reminders.create
data:
  title: Put the bins out
  due: "2026-08-04 20:00:00"
  acknowledgement_policy: default
```

### Create a recurring reminder

```yaml
action: reminders.create_recurring
data:
  title: Monthly report
  first_reminder: "2026-08-03 09:00:00"
  frequency: monthly
  monthly_mode: nth_weekday
  monthly_week: 1
  monthly_weekday: monday
  occurrence_count: 12
```

Date/time values without an explicit timezone use Home Assistant's configured timezone.

Use `response_variable` if you want to capture the returned reminder data.

### Acknowledge a reminder

```yaml
action: reminders.acknowledge
data:
  reminder_id: 05d7c355-f394-40d6-b052-d5da1fc979cb
```

For recurring reminders with more than one outstanding historical occurrence, also provide `occurrence_id`.

### Test delivery from an action

```yaml
action: reminders.test_delivery
data:
  channels:
    - phone
  notify_targets:
    - notify.conors_phone
response_variable: delivery_test
```

The response includes successful and failed delivery methods plus safe error summaries. A channel can appear in both lists if only some targets accepted the message. Reminders checks for missing or unavailable notify entities, missing Companion App services and announcement support on Assist satellites. A successful result means Home Assistant accepted the request. Actual playback or receipt on a physical device cannot be verified. Announcements allow up to three minutes per satellite for speech preparation and playback.

## Using Reminders with conversation agents

Reminders can optionally expose reminder tools to compatible Home Assistant conversation agents.

This can allow requests such as:

- “Remind me to put the bins out at 8.”
- “What reminders do I have tomorrow?”
- “Snooze the bins reminder for an hour.”
- “Cancel my dentist reminder.”
- “Mark that reminder as done.”

To use this, enable the **Reminders** LLM API in the conversation agent's configuration.

Available tools include:

- create one-time reminder
- create recurring reminder
- list reminders
- get reminder details
- update reminder
- delete/cancel reminder
- snooze reminder
- dismiss an occurrence
- complete a task when enabled
- query history

These tools use structured arguments and cannot execute arbitrary Home Assistant services.

Normal Home Assistant ownership rules still apply.

An ordinary user cannot read or change another user's reminders.

If a title matches zero reminders or more than one reminder, the tool asks for clarification. A partial title can suggest candidates. It cannot authorize an edit. For a date range, the list includes the earliest matching date of each series, even if an earlier occurrence is still pending. A projected date appears as `forecast: true`. The real schedule remains unchanged.

When you snooze a delivered repeating reminder, the confirmation gives the retry time in `snoozed_until`. The regular series keeps its own `due` date. Upcoming and voice lists put the earliest alert first. A committed snooze is never labelled as a forecast. If manual completion is enabled, marking a snoozed notification done completes that occurrence. When several alerts need action, select the date you want to complete.

Tool responses contain a compact summary. Use the details tool for the message, recurrence and up to five outstanding dates, or page through history. Tool responses exclude mobile action tokens, delivery destinations and raw trigger payloads.

### Assist satellites without a signed-in user

An administrator can open **Settings → Devices & services → Reminders → Configure**, choose a satellite and assign an active Home Assistant account. Save each assignment separately. Choose **Remove assignment** to revoke access. The change applies to the next request.

**Anyone within speaking distance of an assigned satellite may read, create, change or delete that account’s reminders.** Only assign trusted devices. Mapping an administrator grants access to that account’s reminders only. A signed-in request always uses the signed-in user. Missing, disabled or unassigned satellites have no fallback identity. The conversation agent must pass Home Assistant’s Assist device ID to the Reminders tools.

## Integration developer support

Other integrations can create and synchronize reminders without depending on Reminders' internal storage.

Supported source metadata fields include:

- `source`
- `source_id`
- `source_event`
- `managed_externally`

`create`, `create_recurring`, `create_triggered`, and `update` support these fields. `list` can filter by `source` and `source_id`.

For stable synchronization, prefer the dedicated integration-facing actions below.

### Stable external identity and upsert

`reminders.upsert` identifies an external reminder by:

**owner/user + `source` + `source_id`**

This allows the same source object to have separate reminders for different Home Assistant users without cross-user collisions.

The action accepts a reminder `kind` (`one_time`, `recurring`, or `triggered`) plus the complete desired create payload in `data`. It creates the reminder if the key does not exist or updates the existing externally managed reminder if it does.

Repeating a one-time schedule preserves a temporary snooze or a completed result. Changing the requested date reschedules the reminder, even if the new date appeared in an earlier occurrence. Omitted acknowledgement and quiet-hours policies revert to their creation defaults.

An existing reminder under the key is never silently taken over if it is not marked `managed_externally`. Changing an existing external reminder to a different semantic kind also requires deleting/reconciling it first rather than silently converting it.

Example:

```yaml
action: reminders.upsert
response_variable: upsert_result
data:
  source: annual_events
  source_id: passport_renewal
  kind: one_time
  data:
    title: Renew passport
    due: "2026-11-01 09:00:00"
```

### Reconcile an external source

`reminders.reconcile_source` lets an integration submit the complete set of source IDs that still exist for one owner/source pair.

Reminders atomically removes stale **externally managed** reminders for that scope. Ordinary user reminders are never swept. A reminder actively in the middle of delivery is skipped and reported in the response so the caller can safely reconcile again later.

### Home Assistant-native rules

`reminders.set_native_rules` exposes the same validated Home Assistant-native activation, delivery, delivery-condition, and completion rule lists used by the advanced panel editor.

Rule configuration is validated before an atomic save. Delivery triggers apply to scheduled reminders. Removing the last delivery trigger releases an existing wait and checks any remaining conditions immediately. On triggered reminders, delivery conditions are checked on each activation. A false result leaves the reminder armed for another hit.

A normal integration reload waits for active notification calls to finish and saves their results. After a restart, a delivery that already passed its gates is retried using the same occurrence and fresh permission checks. A missed-occurrence skip policy only applies to work that had not been claimed. If a provider accepted the original send before Home Assistant could record its result, the retry can produce a duplicate.

### External actions

Externally managed reminders can provide up to five simple external action buttons.

Each action contains only:

- `id`
- `label`

Example:

```yaml
external_actions:
  - id: renewed
    label: Renewed
```

External actions cannot:

- call services
- run templates
- open URLs
- execute arbitrary callbacks

They can coexist with Snooze and Dismiss.

### Lifecycle events

The `reminders_lifecycle` event reports delivery, dismissal, manual or automatic completion, snooze, pause/resume, skip, external action selection, expiry and deletion.

For an initial delivery, a snoozed retry or a follow-up, the event fires after the result is saved. Its `action` is `delivered` if any channel accepted the request and `failed` if none did. The `delivery` object gives `succeeded_channels`, `failed_channels`, `suppressed_channels` and the optional `repeat_attempt` number. To detect a partial failure, check `failed_channels` on a delivered event. A test notification does not create an event.

The current event schema is versioned with `schema_version: 1`. Its safe payload can include:

- `schema_version`
- `action`
- `reminder_id`
- `occurrence_id`
- `user_id`
- `source`
- `source_id`
- `source_event`
- `managed_externally`
- `activation_type`
- `recurring`
- `reminder_status`
- `occurrence_status`
- `event_time`
- `external_action_id` where relevant

Reminder titles and messages are deliberately excluded.

## Reliability and restart behaviour

Reminders persists its state across Home Assistant restarts.

Reminder creation, updates, deletion, snoozing, acknowledgement, recurrence advancement, rule changes, and delivery-state changes are written to storage before the new runtime state is treated as committed.

Before sending a reminder, due work is persisted as `delivering`.

If Home Assistant temporarily cannot check delivery permissions, Reminders waits and checks again before contacting the provider. You can delete the unsent reminder while that retry is queued. A disabled account cannot authorize entity triggers, private delivery targets or administrator-only rules.

If the notification provider returns a result and saving it fails, Reminders keeps that result in memory and retries the write. It checks the current occurrence again before saving, so a later dismissal or deletion still takes effect.

If a delivery task is cancelled, Reminders requeues notifications still waiting for a worker or a permission check. It saves results that already came back. A send interrupted inside the provider has an unknown outcome and stays claimed until the integration reloads or Home Assistant restarts.

Reloading the integration gives pending results one final save attempt and waits for delayed cooldown writes to finish. Cancelling an edit while it is queued discards it. Once a disk write has begun, Reminders waits for its result and keeps a successful change in memory and on disk.

If Home Assistant restarts during delivery, that claim is recovered and retried for both timed and triggered reminders.

This intentionally prefers not losing a reminder. In the rare case where an external notification service accepted a message immediately before Home Assistant crashed, a duplicate notification may be possible after restart.

A fully failed one-time reminder stops rather than entering an automatic retry loop.

For recurring reminders, a failed occurrence is recorded and the series advances to its next scheduled occurrence.

Repeated reminders track each attempt separately. Their next delay starts when the provider finishes, so a slow response cannot trigger an immediate second attempt. Wait for an active delivery to finish before transferring a reminder to another user.

If a timer callback fails, Reminders schedules another check after five seconds. Consecutive failures increase that delay up to five minutes. A future reminder can still wake the scheduler sooner.

If Home Assistant cannot attach a classic trigger listener, Reminders retries that listener separately. Other trigger rules and timed reminders can continue to run.

Resume a paused series before snoozing its next scheduled occurrence. Snoozing a delivery preserves the repeat attempts it has already used. Snoozing an older notification leaves any newer scheduled date in place.

### Isolated delivery and rule health

Timed deliveries share four worker slots across overlapping scheduler runs. Repeats and snoozed retries from earlier occurrences can use up to two of those slots, leaving room for new reminders. The next timer is armed before those workers wait on a provider. Independent channels and phone destinations have timeouts, partial-failure reporting, and deterministic result ordering.

If a non-administrator loses access to one phone or Assist target, remaining authorized targets are still attempted. Reminders records that the channel partially failed; it never reveals restricted entity IDs through another user's reminder list.

When Home Assistant cannot attach a native activation, delivery, or completion listener, the affected reminder displays a warning in **Needs attention**. Native delivery-condition evaluation failures are also visible. For compatibility with the existing safety-biased rule policy, a native delivery-condition error currently **fails open** (the reminder may still deliver); users should review the affected rules.

### Checking scheduler health

Download the integration diagnostics to see how many deadlines are overdue, how many deliveries are awaiting a result, and the age of the oldest claim. A short-lived claim is normal while a provider responds. If the count persists, check the provider and Home Assistant logs for timeouts or storage errors. An interrupted send can repeat on restart.

`scheduler_retry_pending` and `scheduler_retry_in_seconds` show when the scheduler will retry a failed pass. A `missing_timer` warning means timed work exists without a scheduled callback. Check for storage errors, then reload the integration if the warning persists. For `missing_trigger_listener`, check **Needs attention** and review the affected rules and entity permissions. A named trigger with a working registration needs no separate Home Assistant event listener.

## Recurrence timing and daylight saving time

Recurring reminders use the original local date/time as their schedule anchor.

This keeps repeating reminders stable even if an occurrence is:

- delivered late
- snoozed
- missed during downtime

For daylight saving time:

- an ambiguous autumn time uses the first occurrence
- a nonexistent spring time moves forward to the first valid local time after the gap

The same rules are used for both previews and actual delivery scheduling.

## Security and privacy

Reminder ownership is enforced in the backend using Home Assistant user IDs.

Every:

- action
- WebSocket command
- history query
- preference change
- delivery test
- conversation tool

checks the authenticated Home Assistant user.

The frontend panel is not treated as a security boundary.

Normal users can access only their own reminders, preferences, and history.

Administrators may explicitly target another user.

Diagnostics deliberately exclude:

- reminder text
- user IDs
- notification targets
- reminder history content

## Storage and migration

**Back up the full Home Assistant configuration before upgrading.** This release migrates the storage format automatically. To roll back to an older version, restore the matching pre-upgrade backup as well. Older versions cannot read the new format.

Storage schema 2.1 includes:

- anchored recurrence patterns and limits
- per-user delivery, dismissal, history, and quiet-hours preferences
- occurrence history and delivery/retry state
- triggered-reminder state, cooldowns, availability, and expiry
- context-aware delivery and automatic-completion state
- escalation state
- Companion App action state
- durable trigger-duration waits
- external source metadata and native rule configuration

Migration from storage versions 1.0–1.8 preserves compatible reminder data, including IDs, owners, content, due times, recurrence anchors, source metadata, and existing history.

Migration also supplies conservative defaults for features introduced after older schemas, including acknowledgement, quiet hours, trigger lifecycle state, escalation, mobile actions, and durable trigger-duration tracking.

The main file, `.storage/reminders.storage`, keeps the live schedule, current occurrences, outstanding work and preferences. Older resolved rows from the same reminder can live in a separate file under `.storage/reminders.history/`. A title edit does not rewrite these files. Each changed file is saved before the main file is atomically replaced. Unused files can then be removed. The full history is still available to the panel, actions and conversation tools subject to the same owner and retention rules.

Back up and restore these together with `.storage/reminders.persistent_cleanup`, which tracks notification cleanup. For a manual filesystem copy, stop Home Assistant first.

### Storage recovery

If Home Assistant reports a Reminders write failure in **Settings → System → Repairs**, check free space, permissions and the logs. Retry any rejected edit after fixing the problem. A successful write to the affected store clears its notice. Overdue work retries with bounded backoff. A temporary I/O failure during setup asks Home Assistant to retry the entry.

If a reminder or preference cannot be parsed, it stays out of the scheduler and the panel. Its raw record remains in the original file until the next save, which moves it into the private `data.quarantine` section of `.storage/reminders.storage`. The Repairs notice stays active while quarantined records exist. If a user's preferences are unreadable, Reminders suspends automatic history deletion for that user until valid preferences are restored or saved. The panel still applies the default history display limits in the meantime. Back up the entire configuration, including hidden files. Restore from a known good backup or, with Home Assistant stopped, have an administrator examine the quarantined records offline. Correct and move each record back to its original collection under its original ID, taking care to preserve newer edits. Remove recovered copies from quarantine and restart. Never post raw storage files publicly. Invalid collection layouts block loading to prevent an empty overwrite.

If an individual history file is missing, damaged or belongs to a different reminder, its older rows are unavailable. Live deliveries and intact histories remain usable. A Repairs notice appears, and Reminders preserves the reference in `data.quarantine` under `history_files` on the next save. Restore a matching full backup for recovery. Avoid manually combining history from different snapshots.

## Deliberate limitations

- Companion App notification actions require an explicitly selected `notify.mobile_app_*` service.
- Generic Notify entities receive normal notifications without Reminders action buttons.
- Conversation tools work only when the Reminders LLM API is enabled for the selected conversation agent.
- Conversation-agent user security depends on Home Assistant request context being passed correctly.
- Raw RRULE import/export is not the primary UI.
- Failed initial deliveries do not automatically retry forever.
- Repeated reminders/escalation must be enabled explicitly.
- Quiet hours use Home Assistant's configured timezone because Home Assistant does not currently expose a separate timezone for each user.
- Home Assistant 2026.7 does not expose a valid user selector for generic action schemas, so advanced admin `user_id` fields may appear as text fields in action configuration.
- The bounded built-in trigger editor deliberately does not include arbitrary service execution, webhooks, custom radius calculations, or automatic automation generation.

For more complex logic, use Home Assistant-native rules, a normal Home Assistant automation, or a named trigger.

### Multi-user permission boundaries

Reminders follows Home Assistant user permissions. Non-administrator reminder owners can only use classic state, numeric-state and zone triggers for entities they may read, and phone/Assist entity targets they may control. Home Assistant event triggers, arbitrary Home Assistant-native rules, and explicit Companion App service targets require an administrator-owned reminder because Home Assistant does not expose a safe per-user permission check for those global/service-level capabilities. Permissions are checked again when a delayed reminder actually delivers, so revoking access also revokes future delivery to that target.

## Technical architecture

For users interested in how Reminders avoids unnecessary Home Assistant overhead:

- no per-reminder Home Assistant entities
- no per-reminder automations
- no polling loop
- no Recorder tables
- no external database
- no per-occurrence Home Assistant objects
- one exact next-due callback is scheduled for the integration
- equivalent bounded trigger definitions can share listeners
- Home Assistant-native rule listeners are attached only while relevant
- trigger listeners are rebuilt from storage at startup
- unused listeners are removed after edits, deletion, completion, expiry, or unload
- history is kept in bounded integration storage

## Development

```text
python -m pip install -r requirements-test.txt
python -m ruff format --check .
python -m ruff check .
python -m mypy custom_components/reminders
python -m pytest
cd frontend
npm run build
npm run lint
npm test
```

Run `python -m scripts.benchmark_reminders` from the repository root to measure history pages, in-memory changes, local atomic saves, history file sizes and event-loop delays. It uses synthetic reminders in a temporary directory. Compare runs on the same host and Home Assistant version.

CI covers HA 2026.7.0, 2026.9.4, 2026.10.4, 2026.11.3 and the current pinned release, including a real disk and persistent notification recovery test. A non-blocking job checks the newest compatible Home Assistant package including pre-releases. CI additionally runs Hassfest, HACS validation and the [authenticated browser checks](frontend/e2e/README.md). The release workflow requires the same browser matrix to pass on the staged candidate.

See [LICENSE](LICENSE).
