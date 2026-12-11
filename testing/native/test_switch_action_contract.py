"""M1 (#2660) and M2 (#2661): the switch action a Workflow part declares is the registered
contract the Console consumes (CX-Q2).

EXPECTED LITERALS come from the Console registry, never from rey_lib source:

* id ``"workflow_enabled"`` -- rey_console frontend/src/action_registry/actions.ts:519
  (``WORKFLOW_ENABLED``), :520 (``workflowEnabledAction``), registered in ``REGISTERED``
  (:632). The Console reads ``action.id`` (map_panel/providers/workflow_map.ts:55-60) and
  resolves it with ``registered(id)`` (action_registry/asControl.ts:56-57; map_box.ts:199,
  :231-233): an id the registry cannot answer for is "never answered with a fabricated button,
  and there is no fallback action". The lookup is exact and case sensitive.
* role.act ``"toggle"`` -- workflow_panel/projection.ts:236-238, ``isBoxControl`` places an
  action on its own box or row when ``action.role?.act === "toggle"`` (the WorkflowAction role
  shape is :216-226).
* role.on (M2) -- action_registry/declaredAction.ts:17-21, ``DeclaredActionRole`` declares
  ``act: string; on: string``. M2 asserts the key is present only: its VALUE ``enabled`` is
  excluded until owner decision D2 (the Console's toggle consumer does not read it).

Owner statements: #2131, #2206, #2200 (the On/Off a part declares and the box/row it is
drawn on). ``SwitchActionContract`` is the reusable contract: every part kind inherits the one
``WorkflowPart.switch_action`` and is held to it.
"""

from __future__ import annotations

from typing import Any

import pytest

from native.fixtures import WorkflowFixture


class SwitchActionContract:
    """The registered switch action, asked of every kind of Workflow part."""

    REGISTERED_ID = "workflow_enabled"
    BOX_ROUTING_ACT = "toggle"

    def parts(self) -> dict[str, Any]:
        """One part of every kind, built through the fixture's public interface."""
        fixture = WorkflowFixture("a", "b", "c")
        step = fixture.step("a")
        group = fixture.group("group", step, fixture.step("b"))
        workflow, _told = fixture.workflow(group, fixture.step("c"))
        return {"step": step, "group": group, "process": workflow.processes[0],
                "workflow": workflow}

    @pytest.fixture(params=("step", "group", "process", "workflow"))
    def action(self, request: pytest.FixtureRequest) -> dict[str, Any]:
        """The switch action one kind of part declares."""
        return self.parts()[request.param].switch_action()


class TestTheSwitchActionIsRegisteredUnderTheConsoleId(SwitchActionContract):
    """M1: the action id the Console registry answers for."""

    def test_the_action_declares_an_id(self, action: dict[str, Any]) -> None:
        """The Console reads ``action.id`` (workflow_map.ts:55-60)."""
        assert "id" in action

    def test_the_id_is_the_registered_workflow_enabled(self, action: dict[str, Any]) -> None:
        """Exactly ``workflow_enabled``, case sensitive (actions.ts:519, :632; asControl.ts:56-57)."""
        assert action["id"] == self.REGISTERED_ID


class TestTheSwitchActionRoutesToItsBox(SwitchActionContract):
    """M1: the role the Console routes the action by."""

    def test_the_action_declares_a_role(self, action: dict[str, Any]) -> None:
        """The Console reads ``action.role`` (projection.ts:216-226)."""
        assert "role" in action

    def test_the_role_declares_act(self, action: dict[str, Any]) -> None:
        """The Console reads ``role.act`` (projection.ts:236-238)."""
        assert "act" in action["role"]

    def test_the_act_is_toggle(self, action: dict[str, Any]) -> None:
        """Exactly ``toggle``, case sensitive: the action is drawn on its box or row
        (projection.ts:236-238)."""
        assert action["role"]["act"] == self.BOX_ROUTING_ACT


class TestTheSwitchActionRoleDeclaresOn(SwitchActionContract):
    """M2: the declared typed role shape carries ``on`` (declaredAction.ts:17-21)."""

    def test_the_role_declares_the_on_key(self, action: dict[str, Any]) -> None:
        """The key ``on`` is present, case sensitive. Its value is not asserted (D2)."""
        assert "on" in action["role"]
