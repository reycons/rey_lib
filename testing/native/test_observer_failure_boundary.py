"""F4 (#2653): the observer-failure boundary, through the real report and a real execution.

Approved statement the expectations follow (#1045, owner-accepted; CX-Q3): the Workflow keeps an
observer's original AppError or converts a foreign failure to an AppError with the failure as
its cause; reports it once by ``AppError.report`` with the Workflow's context and its
originating module; still tells the next observer; and preserves the execution and Run
lifecycle. Rule 79: ``AppError.report`` is the one way a failure becomes an ERROR record.
#2325: the display observer is told each change.

Nothing is replaced: the real ``AppError.report`` writes to the public log boundary, which the
test observes as the records the logging framework hands out (``caplog``), and the observer
raises during a REAL switch and a REAL direction. Expectations take no position on punctuation
or on wording the statement does not give: the Workflow's name appears in the report context,
and the converted error is an AppError caused by the failure.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from rey_lib.errors.error_utils import AppError
from rey_lib.workflow.workflow import Workflow
from tests.conftest import make_db_run_log
from tests.support.workflow_runs import RecordingControl

from native.fixtures import Notifications, WorkflowFixture


class ForeignFailure:
    """What makes a failure the display raises that is not an AppError."""

    def __call__(self, number: int) -> Exception:
        """The numberth failure."""
        return RuntimeError(f"display broke {number}")


class OwnRefusal:
    """What makes the display's own AppError, raised with the cause (or none) it holds."""

    def __init__(self, cause: Optional[Exception]) -> None:
        """Hold the cause every refusal is raised with."""
        self.cause = cause

    def __call__(self, number: int) -> Exception:
        """The numberth refusal."""
        refusal = AppError(f"the display refused {number}")
        refusal.__cause__ = self.cause
        return refusal


class FailingObserver:
    """A display observer that raises a new failure each time it is told a change."""

    def __init__(self, failure: Callable[[int], Exception]) -> None:
        """Hold what makes the nth failure."""
        self.failure = failure
        self.raised: list[Exception] = []

    def changed(self, _workflow: Any, _notification: Optional[str] = None) -> None:
        """Raise the next failure."""
        self.raised.append(self.failure(len(self.raised)))
        raise self.raised[-1]


class Scenario:
    """One Workflow of one step, observed by a working observer, an optional failing one,
    and a working observer after it; and the real act the failure happens during."""

    def __init__(self, failing: Optional[FailingObserver], where: Path) -> None:
        """Build through the constructors; ``where`` holds the real run log of a direction."""
        fixture = WorkflowFixture("a")
        self.step = fixture.step("a")
        self.control = RecordingControl()
        self.workflow, self.ahead = fixture.workflow(
            self.step, control=self.control, log=make_db_run_log(where))
        if failing is not None:
            self.workflow.observe(failing)
        self.after = Notifications()
        self.workflow.observe(self.after)

    def act(self) -> Any:
        """The real act, answering what it settled: each scenario does its own."""
        raise NotImplementedError(f"{type(self).__name__} does not implement act.")

    def recorded_runs(self) -> list[tuple[int, Optional[str]]]:
        """The child Runs the recording Control holds under the Application Run, each with the
        terminal status the Control was given for it (None while it was given none): the
        established boundary a Run settles through (``Run.finish`` -> ``finish_run_manifest``)."""
        return [(row["run_id"], row["status"]) for row in self.control.children(self.workflow)]

    def settled_runs(self) -> list[tuple[int, Optional[str]]]:
        """The Runs the act made, each with the state its owner settled in: each scenario states
        its own."""
        raise NotImplementedError(f"{type(self).__name__} does not implement settled_runs.")


class Switching(Scenario):
    """The step is switched Off."""

    def act(self) -> Any:
        """Switch the step; whether it is enabled."""
        self.step.set_enabled(False)
        return self.step.enabled

    def settled_runs(self) -> list[tuple[int, Optional[str]]]:
        """A switch makes no Run."""
        return []


class Directing(Scenario):
    """The Workflow is directed to the end."""

    def act(self) -> Any:
        """Direct the Workflow; the step state and the direction outcome it ended in."""
        return (self.workflow.direct(), self.step.state)

    def settled_runs(self) -> list[tuple[int, Optional[str]]]:
        """The step's own Run, the one the step holds, with the state the step settled in."""
        return [(self.step.current_run.run_id, self.step.state)]


class Reports:
    """The ERROR records the Workflow's module made while a scenario ran."""

    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        """Take the records the logging framework handed out."""
        self.records = [one for one in caplog.records
                        if one.name == Workflow.__module__ and one.levelno == logging.ERROR]

    def errors(self) -> list[BaseException]:
        """The error each report carried as its exc_info."""
        return [one.exc_info[1] for one in self.records]


SCENARIOS = pytest.mark.parametrize("scenario", [Switching, Directing],
                                    ids=["a switch", "a direction"])


class TestObserverFailureBoundary:
    """#1045 at the Workflow: converted or kept, reported once, the next told, lifecycle kept."""

    @SCENARIOS
    def test_a_failing_observer_does_not_change_what_the_act_settles_or_who_is_told(
            self, scenario: type, tmp_path: Path) -> None:
        """The act settles as it does with no failing observer, and both working observers are
        told exactly what they are told without one, including after the failing observer."""
        undisturbed = scenario(None, tmp_path / "undisturbed")
        disturbed = scenario(FailingObserver(ForeignFailure()),
                             tmp_path / "disturbed")

        settled_without = undisturbed.act()
        settled_with = disturbed.act()

        assert settled_with == settled_without
        assert disturbed.ahead.told == undisturbed.ahead.told
        assert disturbed.after.told == undisturbed.after.told
        assert disturbed.after.count >= 1
        # The Run lifecycle (#1045): the same child Run the step holds is settled in the Control
        # with the terminal state its step settled in, as it is with no failing observer.
        assert disturbed.recorded_runs() == disturbed.settled_runs()
        assert undisturbed.recorded_runs() == undisturbed.settled_runs()
        assert disturbed.recorded_runs() == undisturbed.recorded_runs()

    @SCENARIOS
    def test_each_failure_is_reported_exactly_once_with_the_workflow_context_and_module(
            self, scenario: type, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """One ERROR report for each failure the observer raised, none for any other cause, made
        by the Workflow's module, whose context names the Workflow."""
        failing = FailingObserver(ForeignFailure())
        watched = scenario(failing, tmp_path)

        watched.act()

        reports = Reports(caplog)
        assert len(failing.raised) >= 1
        assert len(reports.records) == len(failing.raised)
        assert len({id(error) for error in reports.errors()}) == len(failing.raised)
        assert all(watched.workflow.name in one.getMessage() for one in reports.records)

    @SCENARIOS
    def test_a_foreign_failure_is_converted_to_an_apperror_that_keeps_it_as_its_cause(
            self, scenario: type, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Each report carries an AppError whose cause is the very failure the observer raised."""
        failing = FailingObserver(ForeignFailure())
        watched = scenario(failing, tmp_path)

        watched.act()

        errors = Reports(caplog).errors()
        assert len(errors) == len(failing.raised) >= 1
        for error, failure in zip(errors, failing.raised):
            assert isinstance(error, AppError)
            assert error.__cause__ is failure

    @SCENARIOS
    @pytest.mark.parametrize("prior", [None, ValueError("an earlier cause")],
                             ids=["no cause", "an earlier cause"])
    def test_an_observers_own_apperror_is_reported_as_it_is(
            self, scenario: type, prior: Optional[Exception], tmp_path: Path,
            caplog: pytest.LogCaptureFixture) -> None:
        """The very AppError the observer raised is what is reported: not wrapped, and its own
        cause, or none, is still its cause."""
        failing = FailingObserver(OwnRefusal(prior))
        watched = scenario(failing, tmp_path)

        watched.act()

        errors = Reports(caplog).errors()
        assert len(errors) == len(failing.raised) >= 1
        for error, own in zip(errors, failing.raised):
            assert error is own
            assert error.__cause__ is prior
