"""F2 (#2651): a part's declared switch action, pressed through the host's real dispatcher.

Approved statements the expectations follow, and nothing else:

* #2131 -- press semantics: pressing On offers Off, Off offers On, Partial presses to On.
* #2200 -- the switch is explicit: a press sets the part On or Off, as its state says.
* #2327 -- the action's declared rendering payload is the command the display sends.
* #1325, #2205 -- the host answers an ``operate`` command by having the named part operate,
  and answers ``{"updated": {...}, "request_id"}`` (or ``{"error", ...}`` when refused), as
  ``serve`` documents.

The command pressed is the one the part DECLARES (``switch_action()["command"]``), sent on a
channel to the real ``workflow_app.serve`` (68354cd, read-only test dependency), which finds the
part and has it operate. The target state comes from the statements above, never from the
action's own argument.
"""

from __future__ import annotations

import pytest

from rey_lib.workflow.workflow_step import SWITCH_OFF, SWITCH_ON

from native.host_fixtures import ServedParts


class TestPressingTheDeclaredSwitchThroughTheHost:
    """What the display's press does to the part, answered by the real dispatcher."""

    @pytest.fixture()
    def served(self) -> ServedParts:
        """A fresh Workflow, served by the real host."""
        return ServedParts()

    #: part name: (the state it shows before the press, the state #2131 says the press sets)
    PRESS = {
        "on_group": ("on", SWITCH_OFF),
        "partial_group": ("partial", SWITCH_ON),
        "off_group": ("off", SWITCH_ON),
        "workflow": ("partial", SWITCH_ON),
    }

    @pytest.mark.parametrize("name", sorted(PRESS))
    def test_the_part_shows_the_state_the_press_is_specified_from(
            self, served: ServedParts, name: str) -> None:
        """The precondition: the part is in the state #2131's press semantics are stated for."""
        shown, _ = self.PRESS[name]

        assert served.by_name[name].switch_state == shown

    @pytest.mark.parametrize("name", sorted(PRESS))
    def test_pressing_what_it_offers_switches_the_part_as_2131_says(
            self, served: ServedParts, name: str) -> None:
        """On presses to Off; Off and Partial press to On."""
        _, target = self.PRESS[name]

        served.press(name)

        assert served.by_name[name].switch_state == target

    @pytest.mark.parametrize("name", sorted(PRESS))
    def test_the_host_answers_the_press_it_dispatched(
            self, served: ServedParts, name: str) -> None:
        """The host dispatched it: answered as updated, to the request, with no error."""
        channel = served.press(name)

        assert channel.answers("error") == []
        assert channel.answers("updated") == [
            {"updated": {"object": served.by_name[name].key, "operation": "set_enabled"},
             "request_id": "press"}]
