"""S3 (#2659): a direction executes exactly the model's On steps (#2200, #2220)."""

from collections import Counter
from tempfile import TemporaryDirectory

from hypothesis import settings
from hypothesis.stateful import initialize, rule

from native.test_switching_sequences import EditingAndSwitchingMachine
from rey_lib.run.run import SUCCEEDED
from tests.conftest import make_db_run_log
from tests.support.workflow_runs import RecordingControl


class DirectedSequencesMachine(EditingAndSwitchingMachine):
    """Run the existing edit and switch sequences with a real Workflow direction."""

    def __init__(self) -> None:
        self.directory = TemporaryDirectory()
        super().__init__(control=RecordingControl(), log=make_db_run_log(self.directory.name))

    def teardown(self) -> None:
        self.directory.cleanup()
        super().teardown()

    @initialize()
    def start_from_a_group_in_a_group(self) -> None:
        super().start_from_a_group_in_a_group()
        first = self.world.reachable_steps(self.world.model)[0]
        self.world.switch(first.name, False)
        self.direct_the_current_path()

    @rule()
    def direct_the_current_path(self) -> None:
        """Compare recorded operation calls with the independent model after the edits."""
        expected = Counter(step.name for step in self.world.reachable_steps(self.world.model)
                           if step.on)
        executed = self.world.fixture.performed_steps
        before = len(executed)
        outcome = self.world.workflow.direct()
        assert Counter(executed[before:]) == expected, f"after {self.world.history}"
        if expected:
            assert outcome == SUCCEEDED


DirectedSequencesMachine.TestCase.settings = settings(
    max_examples=200, stateful_step_count=25, deadline=None, database=None, derandomize=True)
TestDirectedSequences = DirectedSequencesMachine.TestCase
