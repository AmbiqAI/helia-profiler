from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "publish.yml"


def _workflow() -> dict[Any, Any]:
    return yaml.safe_load(WORKFLOW_PATH.read_text())


def _triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML reads the bare ``on`` key as boolean True.
    return workflow[True] if True in workflow else workflow["on"]


def test_a_release_can_be_started_by_hand_from_main() -> None:
    workflow = _workflow()
    triggers = _triggers(workflow)
    assert triggers["push"] == {"branches": ["main"]}
    assert "workflow_dispatch" in triggers
    assert workflow["jobs"]["release-please"]["if"] == "github.ref == 'refs/heads/main'"


def test_a_manual_start_releases_as_a_push_does() -> None:
    text = WORKFLOW_PATH.read_text()
    assert "event_name" not in text.lower()
    build = _workflow()["jobs"]["build"]
    validate = next(
        step for step in build["steps"] if step.get("name") == "Validate package version"
    )
    assert 'if [[ "${RELEASE_TAG}" != "v${package_version}" ]]; then' in validate["run"]
