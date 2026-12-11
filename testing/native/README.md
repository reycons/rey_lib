# Native Workflow contracts

Permanent placement under Rey #2713, child of #2691. The files retain the accepted
tests and real object fixtures. They exercise Application identity, action
dispatch, notification origin and errors, switching across containers and runs,
inherited stateful sequences, and exact executed Step identity.

Run on demand from the rey_lib repository root, using the existing evaluation
Python environment with pytest and Hypothesis and the compatible Workflow App
checkout on the import path.

```sh
PYTHONPATH="testing:../workflow_app${PYTHONPATH:+:$PYTHONPATH}" \
  python -m pytest -p no:cacheprovider -q testing/native
```

The placement run used rey_lib `9fc4e69`, workflow_app `6c57a66`, and the
existing Python 3.12 evaluation environment with Hypothesis 6.170.40. It
reported 196 passed.

Acceptance records by file group:

| Files | Rey records |
| --- | --- |
| `fixtures.py`, `test_fixture_identity.py` | #2650 |
| `host_fixtures.py`, `test_switch_press_dispatch.py` | #2651 |
| `recording_owners.py`, `test_owner_origin_and_event.py`, `test_observer_failure_boundary.py` | #2652 and #2653, accepted revision 2 |
| `test_switching_contract.py`, `test_switching_across_processes.py`, `test_switching_lifecycle.py` | #2649, #2654 and #2656 |
| `test_switching_sequences.py`, `test_recorded_sequences.py`, `test_directed_sequences.py` | #2657–#2659, with #2659's accepted shared fixture extension |
| `test_switch_action_contract.py` | #2660 and #2661 |

The other accepted corrective tests stay with their existing repository owners.
