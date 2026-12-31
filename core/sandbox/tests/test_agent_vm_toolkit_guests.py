"""Use the same private example image for two consecutive offline skills."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core.orchestration import skill_dispatch as skill
from core.sandbox.tests.test_agent_vm_native import guest as guest
from core.sandbox.tests.test_agent_vm_native import probe_settings
from core.testing.proxy_scope import isolated_proxy_scope

pytestmark = [pytest.mark.integration, pytest.mark.fresh_process, pytest.mark.usefixtures("guest")]


@pytest.mark.parametrize("name", ["greeting", "tally"])
def test_fresh_toolkit_skill(tmp_path, name):
    image = Path(os.environ["AGENT_VM_TEST_IMAGE"])
    inventory = json.loads((image / "toolkit-inventory.json").read_bytes())
    assert {"greeting", "tally"} <= inventory["skills"].keys()
    output = tmp_path / "reports"
    output.mkdir()
    with (
        patch.dict(os.environ, probe_settings(tmp_path), clear=True), isolated_proxy_scope(),
        patch.object(skill, "start_lifecycle", return_value=skill.LifecycleStart(output)),
        patch.object(skill, "_complete_lifecycle") as complete,
        patch.object(skill, "fail_lifecycle") as fail,
    ):
        result = skill.run_skill_dispatch(
            command=name, target=tmp_path / "target", tools="Read", budget_usd="1.00",
            timeout_s=210, caller_label="vm-probe", log_label="vm-probe",
            build_prompt=lambda _: name,
        )
        assert result.ran
        complete.assert_called_once()
        fail.assert_not_called()
    assert (output / "report.md").read_text() == name + " " + inventory["recipe_sha256"]
    assert not (output / "sandbox-activity.txt").exists()
    assert not (output / "toolkit-marker").exists()
