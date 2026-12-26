import "./reminders-panel-attention.js";

const Panel = customElements.get("reminders-management-panel");
const proto = Panel?.prototype;

if (proto && !proto.__atomicNativeScheduledInstalled) {
  proto.__atomicNativeScheduledInstalled = true;

  // The ordinary fields and the rules must commit in a single request.
  proto._updateNativeScheduled = function (payload, state) {
    if (state.reminder?.activation_triggers?.length) {
      throw new Error(
        "A native trigger-based reminder cannot be changed directly into a scheduled reminder. Duplicate it as a scheduled reminder instead."
      );
    }

    const data = _without(payload, ["deliver_when", "complete_when"]);
    data.delivery_triggers = state.rules.deliveryTriggers;
    data.delivery_conditions = state.rules.deliveryConditions;
    data.completion_triggers = state.rules.completion;

    return this._call("update_native_scheduled", data);
  };
}

function _without(value, keys) {
  const result = { ...value };
  for (const key of keys) delete result[key];
  return result;
}
