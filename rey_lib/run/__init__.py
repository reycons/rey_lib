"""
The shared run subsystem: identity, lifecycle, state and the canonical run
response.

It composes the existing shared subsystems rather than reimplementing them.
Logging, errors and files keep their own ownership; this binds their outputs to
a run and exposes them as one shape.
"""

from rey_lib.run.identity import establish_run_identity
from rey_lib.run.run import AppExecute, Execution, Run

__all__ = [
    "AppExecute",
    "Execution",
    "Run",
    "establish_run_identity",
]
