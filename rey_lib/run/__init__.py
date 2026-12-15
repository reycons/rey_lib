"""
The shared run subsystem: identity, lifecycle, state and the canonical run
response.

It composes the existing shared subsystems rather than reimplementing them.
Logging, errors and files keep their own ownership; this binds their outputs to
a run and exposes them as one shape.
"""

from rey_lib.run.identity import establish_run_identity
from rey_lib.run.run import Execution, StepExecution

__all__ = [
    "Execution",
    "StepExecution",
    "establish_run_identity",
]
