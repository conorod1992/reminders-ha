"""Release-facing metadata and documentation contract tests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import yaml
from homeassistant.core import SupportsResponse

from custom_components.reminders import const
from custom_components.reminders.interop_services import async_register_interop_services
from custom_components.reminders.models import WhileAwaitingAcknowledgement
from custom_components.reminders.services import async_register_services

ROOT = Path(__file__).parents[1]
INTEGRATION = ROOT / "custom_components" / "reminders"


def _public_services() -> set[str]:
    return {
        value
        for name, value in vars(const).items()
        if name.startswith("SERVICE_") and isinstance(value, str)
    }


def _select_values(field: dict[str, Any]) -> set[str]:
    options = field["selector"]["select"]["options"]
    return {
        str(option["value"] if isinstance(option, dict) else option)
        for option in options
    }


def test_all_registered_services_have_action_metadata_and_icons() -> None:
    services = yaml.safe_load(
        (INTEGRATION / "services.yaml").read_text(encoding="utf-8")
    )
    icons = json.loads((INTEGRATION / "icons.json").read_text(encoding="utf-8"))[
        "services"
    ]
    expected = _public_services()

    assert expected == set(services)
    assert expected == set(icons)


def test_triggered_acknowledgement_options_match_runtime_enum() -> None:
    services = yaml.safe_load(
        (INTEGRATION / "services.yaml").read_text(encoding="utf-8")
    )
    expected = set(WhileAwaitingAcknowledgement)

    for service in ("create_triggered", "update"):
        field = services[service]["fields"]["while_awaiting_acknowledgement"]
        assert _select_values(field) == expected


def test_readme_names_current_storage_schema() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert (
        f"Storage schema {const.STORAGE_VERSION}.{const.STORAGE_MINOR_VERSION}"
        in readme
    )


def test_release_requires_browser_matrix_on_the_same_staged_candidate() -> None:
    workflows = ROOT / ".github" / "workflows"
    browser = yaml.safe_load((workflows / "browser.yml").read_text(encoding="utf-8"))
    jobs = yaml.safe_load((workflows / "release.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]
    assert jobs["browser"]["uses"] == "./.github/workflows/browser.yml"
    assert jobs["browser"]["permissions"] == {"contents": "read"}
    assert jobs["browser"]["with"]["release_version"] == "${{ inputs.version }}"
    assert jobs["release"]["needs"] == "browser"
    assert jobs["release"]["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    triggers = browser.get("on", browser.get(True))
    assert {"pull_request", "workflow_call"} <= triggers.keys()
    assert "release_version" in triggers["workflow_call"]["inputs"]
    job = browser["jobs"]["browser"]
    assert "ha-versions" in job["needs"]
    steps = job["steps"]
    stage = next(
        i for i, step in enumerate(steps) if "prepare_release.py" in step.get("run", "")
    )
    start = next(
        i for i, step in enumerate(steps) if "docker run" in step.get("run", "")
    )
    assert stage < start
    assert "-p 127.0.0.1:8123:8123" in steps[start]["run"]
    bootstrap = next(
        step
        for step in steps
        if "node frontend/e2e/bootstrap.mjs" in step.get("run", "")
    )
    assert bootstrap["run"].startswith("umask 077\n")
    for browser_job in browser["jobs"].values():
        checkout = next(
            step
            for step in browser_job["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["persist-credentials"] is False
    assert steps[stage]["env"]["VERSION"] == "${{ inputs.release_version }}"
    assert any("npm ci" in step.get("run", "") for step in steps)
    run = next(step for step in steps if "npm run test:e2e" in step.get("run", ""))
    assert run["env"]["HA_E2E_MUTATE"] == run["env"]["HA_E2E_DISPOSABLE"] == "1"
    assert run["env"]["HA_NONADMIN_STORAGE_STATE"]
    assert run["env"]["HA_STORAGE_STATE"]


def test_browser_runner_uses_exact_locked_playwright_version() -> None:
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    version = package["devDependencies"]["@playwright/test"]
    assert version == lock["packages"]["node_modules/@playwright/test"]["version"]
    assert version == lock["packages"]["node_modules/playwright"]["version"]


def test_documented_actions_match_registered_inputs_and_response_requirements() -> None:
    services = Mock()
    services.has_service.return_value = False
    hass = SimpleNamespace(services=services)
    async_register_services(hass)
    async_register_interop_services(hass)
    registered = {
        f"{call.args[0]}.{call.args[1]}": (
            call.args[3],
            call.kwargs["supports_response"],
        )
        for call in services.async_register.call_args_list
    }
    source = (ROOT / "README.md").read_text(encoding="utf-8")
    checked = set()
    for block in re.findall(r"```yaml\n(.+?)\n```", source, re.S):
        if "action: reminders." not in block:
            continue
        example = yaml.safe_load(block)
        for step in example.get("actions", [example]):
            name = step["action"]
            if not name.startswith("reminders."):
                continue
            schema, response = registered[name]
            schema(step.get("data", {}))
            if response is SupportsResponse.ONLY:
                assert step.get("response_variable"), name
            if name == "reminders.fire_trigger" and "triggers" in example:
                assert step["data"]["user_id"]
            checked.add(name)
    assert {"reminders.upsert", "reminders.fire_trigger"} <= checked
