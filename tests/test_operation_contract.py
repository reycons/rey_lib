"""The operation contract check and review (backlog 939).

A workflow operation publishes a JSON Schema 2020-12 contract_definition and a
contract_sample conforming to it. The check refuses an unusable contract when a
registration loads; the review splits what live settings break into unsupported
keys (tolerated) and violations (refused).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from rey_lib.config.applications import (
    ApplicationCapability, ApplicationContract, ApplicationOperation, _capabilities, _operations,
)
from rey_lib.errors.error_utils import AppError, ConfigError

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"


def _definition(**extra: Any) -> dict[str, Any]:
    return {
        "$schema": _SCHEMA,
        "type": "object",
        "properties": {"source": {"type": "string"}, "limit": {"type": "integer", "minimum": 1}},
        "required": ["source"],
        "additionalProperties": False,
        **extra,
    }


def _operation(definition: Any, sample: Any = None) -> ApplicationOperation:
    return ApplicationOperation(name="op", contract_definition=definition, contract_sample=sample)


def _capability(contract: Any) -> ApplicationCapability:
    return ApplicationCapability(key="file.text", description="d", target_kinds=("file",),
                                 input_contract=contract)


class TestCheckContract:
    def test_a_valid_contract_is_accepted(self) -> None:
        _operation(_definition(), {"source": ""}).check("app.op")

    @pytest.mark.parametrize(("definition", "sample", "message"), [
        (None, {}, "no contract_definition object"),
        (_definition(), None, "no contract_sample object"),
        ({**_definition(), "$schema": "http://json-schema.org/draft-07/schema#"}, {"source": ""}, "JSON Schema 2020-12"),
        ({**_definition(), "type": "objekt"}, {"source": ""}, "not valid JSON Schema"),
        (_definition(), {}, "contract_sample does not satisfy"),
        (_definition(), {"source": "", "typo": 1}, "contract_sample does not satisfy"),
    ], ids=["no_definition", "no_sample", "other_dialect", "invalid_schema", "sample_missing_required", "sample_unsupported_key"])
    def test_an_unusable_contract_is_refused(self, definition: Any, sample: Any, message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            _operation(definition, sample).check("app.op")


class TestReview:
    def test_settings_that_satisfy_the_contract_have_nothing_to_say(self) -> None:
        assert _operation(_definition()).review({"source": "x", "limit": 2}) == ([], [])

    def test_unsupported_keys_and_violations_are_told_apart(self) -> None:
        unsupported, violations = _operation(_definition()).review({"limit": 0, "typo": 1})
        assert unsupported == ["(settings): Additional properties are not allowed ('typo' was unexpected)"]
        assert violations == [
            "(settings): 'source' is a required property",
            "limit: 0 is less than the minimum of 1",
        ]

    def test_a_violation_is_named_by_its_path(self) -> None:
        definition = {
            "$schema": _SCHEMA, "type": "object",
            "properties": {"sources": {"type": "array", "items": {
                "type": "object", "properties": {"name": {"type": "string"}}}}},
        }
        assert _operation(definition).violations({"sources": [{"name": 1}]}) == [
            "sources[0].name: 1 is not of type 'string'",
        ]

    def test_a_part_of_the_contract_judges_a_value_by_the_same_pass(self) -> None:
        operation = _operation(_definition())
        part = {"type": "integer", "minimum": 1}

        assert operation.review(0, part) == ([], ["(settings): 0 is less than the minimum of 1"])
        assert operation.violations("x", part) == ["(settings): 'x' is not of type 'integer'"]
        assert operation.violations(2, part) == []


class TestTheTwoDeclarationsInheritOneContractBehaviour:
    def test_each_states_its_schema_beside_its_own_public_field(self) -> None:
        definition = _definition()

        assert _operation(definition).contract is definition
        assert _capability(definition).contract is definition
        assert _capability(definition).input_contract is definition

    def test_the_behaviour_is_stated_once_by_the_base(self) -> None:
        for name in ("check", "findings", "violations", "review"):
            assert name in vars(ApplicationContract)
        for name in ("findings", "violations", "review"):
            assert name not in vars(ApplicationOperation)
            assert name not in vars(ApplicationCapability)
        assert "check" not in vars(ApplicationCapability)
        assert issubclass(ApplicationOperation, ApplicationContract)
        assert issubclass(ApplicationCapability, ApplicationContract)

    def test_a_capability_is_checked_and_judged_as_an_operation_is(self) -> None:
        _capability(_definition()).check("app.file.text")

        assert _capability(_definition()).violations({"limit": 0}) == \
            _operation(_definition()).violations({"limit": 0})
        with pytest.raises(ConfigError, match="no contract_definition object"):
            _capability(None).check("app.file.text")
        with pytest.raises(ConfigError, match="JSON Schema 2020-12"):
            _capability({"$schema": "http://json-schema.org/draft-07/schema#"}).check("a.b")
        with pytest.raises(ConfigError, match="not valid JSON Schema"):
            _capability({"type": "objekt"}).check("a.b")

    def test_the_sample_is_the_operations_alone(self) -> None:
        _capability(_definition()).check("app.file.text")
        with pytest.raises(ConfigError, match="no contract_sample object"):
            _operation(_definition()).check("app.op")

    def test_a_declaration_is_equal_and_hashed_as_it_always_was(self) -> None:
        assert _capability(_definition()) == _capability(_definition())
        assert hash(_capability(_definition())) == hash(_capability({"type": "string"}))
        assert hash(_operation(_definition())) == hash(_operation({"type": "string"}))

    def test_an_invalid_declaration_is_never_registered(self) -> None:
        with pytest.raises(ConfigError, match="no contract_definition object"):
            _capabilities({"capabilities": [{
                "key": "file.text", "description": "d", "target_kinds": ["file"],
                "access": "read"}]}, "app")
        with pytest.raises(ConfigError, match="no contract_sample object"):
            _operations({"workflow_operations": [{
                "name": "op", "contract_definition": _definition()}]}, "app")
        (built,) = _capabilities({"capabilities": [{
            "key": "file.text", "description": "d", "target_kinds": ["file"],
            "input_contract": _definition(), "access": "read"}]}, "app")
        assert built == _capability(_definition())


class TestTheRegistrationIsReadWithItsContract:
    def test_an_operation_carries_its_contract(self) -> None:
        (built,) = _operations({"workflow_operations": [{
            "name": "op", "description": "d",
            "contract_definition": _definition(), "contract_sample": {"source": ""},
        }]}, "app")
        assert built == ApplicationOperation(
            name="op", description="d",
            contract_definition=_definition(), contract_sample={"source": ""},
        )

    def test_the_retired_parameters_list_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="publishes a parameters list"):
            _operations({"workflow_operations": [{
                "name": "op", "parameters": [],
                "contract_definition": _definition(), "contract_sample": {"source": ""},
            }]}, "app")

    def test_an_operation_without_a_contract_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="no contract_definition object"):
            _operations({"workflow_operations": [{"name": "op"}]}, "app")


def _readable() -> dict[str, Any]:
    """A contract with every kind of setting the editor text is read for."""
    return {
        "$schema": _SCHEMA, "type": "object", "additionalProperties": False,
        "properties": {
            "limit": {"type": "integer", "minimum": 1},
            "dry": {"type": "boolean"},
            "ratio": {"type": "number"},
            "mode": {"oneOf": [{"const": "full"}, {"const": 3}]},
            "tags": {"type": "array", "items": {"type": "string"}},
            "free": {"description": "no declared type"},
            "nested": {"type": "object", "properties": {"deep": {"type": "integer"}}},
            "variant": {"type": "object", "oneOf": [
                {"properties": {"kind": {"const": "a"}, "size": {"type": "integer"}}},
                {"properties": {"kind": {"const": "b"}, "size": {"type": "string"}}}]},
        },
    }


class TestTheOperationInterpretsItsContractAtASettingPath:
    def test_the_contract_is_read_at_a_key_an_index_and_a_variant(self) -> None:
        operation = _operation(_readable())

        assert operation.specification_at(["limit"]) == {"type": "integer", "minimum": 1}
        assert operation.specification_at(["tags", 0]) == {"type": "string"}
        assert operation.specification_at(["nested", "deep"]) == {"type": "integer"}
        assert operation.specification_at(["nope"]) is None
        assert operation.specification_at(["limit", "deeper"]) is None
        assert operation.specification_at(["variant", "size"], {"variant": {"kind": "a"}}) \
            == {"type": "integer"}
        assert operation.specification_at(["variant", "size"], {"variant": {"kind": "b"}}) \
            == {"type": "string"}

    def test_the_declared_type_and_the_constants_are_the_contracts(self) -> None:
        operation = _operation(_readable())

        assert operation.declared_type(["dry"]) == "boolean"
        assert operation.declared_type(["free"]) is None
        assert operation.declared_type(["nope"]) is None
        assert operation.constants(["mode"]) == ["full", 3]
        assert operation.constants(["limit"]) == []

    def test_a_declared_type_reads_its_literals_and_leaves_the_rest_as_text(self) -> None:
        operation = _operation(_readable())

        assert operation.read(["dry"], {}, "true") is True
        assert operation.read(["dry"], {}, "false") is False
        assert operation.read(["limit"], {}, "5") == 5
        assert operation.read(["ratio"], {}, "2.5") == 2.5
        assert operation.read(["nested"], {}, '{"deep": 1}') == {"deep": 1}
        assert operation.read(["free"], {}, '{"deep": 1}') == '{"deep": 1}'
        assert operation.read(["mode"], {}, "3") == "3"
        for path, text in ((["dry"], "yes"), (["limit"], "x"), (["tags"], "[1")):
            with pytest.raises(ValueError):
                operation.read(path, {}, text)

    def test_the_operation_does_not_reach_the_form_rendering(self) -> None:
        import rey_lib.config.applications as applications

        assert not hasattr(applications, "_as_text")
        assert not hasattr(applications, "setting_form")


@pytest.fixture()
def _step(tmp_path: Path) -> Any:
    """Builds a step of the readable operation inside its Workflow, through the public
    constructors; the Workflow is what resolves and refuses the step's edits."""
    from types import SimpleNamespace

    from rey_lib.config.applications import Application
    from rey_lib.workflow.workflow import Workflow
    from rey_lib.workflow.workflow_process import WorkflowProcess
    from rey_lib.workflow.workflow_step import WorkflowStep
    from tests.conftest import make_db_run_log
    from tests.support.workflow_runs import RecordingControl

    def build(settings: dict[str, Any]) -> Any:
        application = Application(
            name="app", workflow_operations=(_operation(_readable()),),
            approved_implementations={"op": lambda *_arguments: None})
        step = WorkflowStep(id="s", process_name="p", label="s", ordinal=1,
                            application=application, operation_name="op",
                            settings=settings)
        process = WorkflowProcess(name="p", application=application, config={}, path=[step])
        Workflow(workflow_id=1, name="wf", enabled=True, config={}, processes=[process],
                 control=RecordingControl(), runtime=SimpleNamespace(),
                 log=make_db_run_log(tmp_path), run_id=1)
        return step

    return build


class TestTheStepReadsTheEditorTextOfItsSettings:
    @pytest.mark.parametrize(("name", "text", "stated"), [
        ("limit", "5", {"limit": 5}),
        ("dry", "true", {"dry": True}),
        ("ratio", "2.5", {"ratio": 2.5}),
        ("mode", "3", {"mode": 3}),
        ("mode", "full", {"mode": "full"}),
        ("tags", "a, b,c", {"tags": ["a", "b", "c"]}),
        ("free", '{"k": 1}', {"free": {"k": 1}}),
        ("free", "plain", {"free": "plain"}),
        ("nested.deep", "7", {"nested": {"deep": 7}}),
    ])
    def test_the_text_becomes_the_value_it_states(self, _step: Any, name: str, text: str,
                                                  stated: dict[str, Any]) -> None:
        step = _step({})

        step.update(name, text)

        assert step.configured_settings == stated
        assert step.settings == stated

    def test_blank_clears_the_setting(self, _step: Any) -> None:
        step = _step({"limit": 3, "dry": True})

        step.update("limit", "")

        assert step.settings == {"dry": True}

    @pytest.mark.parametrize(("name", "text", "message"), [
        ("dry", "yes", "step 's': 'yes' is not a boolean value for 'dry'."),
        ("limit", "x", "step 's': 'x' is not a integer value for 'limit'."),
        ("free", "[1, 2", "step 's': '[1, 2' is not a JSON value for 'free'."),
        ("nope", "1", "step 's': operation 'op' has no setting 'nope'."),
    ])
    def test_a_refused_edit_says_why_and_changes_nothing(self, _step: Any, name: str,
                                                         text: str, message: str) -> None:
        step = _step({"limit": 3})
        before = (step.configured_settings, step.settings)

        with pytest.raises(AppError) as refused:
            step.update(name, text)

        assert str(refused.value) == message
        assert (step.configured_settings, step.settings) == before
        assert step.settings is before[1]

    def test_an_accepted_edit_leaves_the_settings_it_replaced_untouched(self, _step: Any) -> None:
        step = _step({"limit": 3})
        held_configured, held_settings = step.configured_settings, step.settings

        step.update("limit", "4")

        assert held_configured == {"limit": 3}
        assert held_settings == {"limit": 3}
        assert step.configured_settings == {"limit": 4}
        assert step.configured_settings is not held_configured

    def test_a_value_the_contract_refuses_is_refused(self, _step: Any) -> None:
        step = _step({"limit": 3})

        with pytest.raises(AppError, match=r"limit: \(settings\): 0 is less than the minimum of 1"):
            step.update("limit", "0")

        assert step.settings == {"limit": 3}


class TestTheStepOwnsThePathsOfItsSettings:
    @pytest.mark.parametrize(("name", "parts"), [
        ("limit", ["limit"]),
        ("tags[1]", ["tags", 1]),
        ("nested.deep", ["nested", "deep"]),
        ("a[0].b.c", ["a", 0, "b", "c"]),
    ])
    def test_a_name_is_the_path_it_states(self, _step: Any, name: str, parts: list[Any]) -> None:
        assert _step({}).setting_path(name) == parts

    @pytest.mark.parametrize("name", ["", "a..b", "a[", "a b[x]", "a.[0]"])
    def test_what_is_no_path_is_refused_in_the_steps_words(self, _step: Any, name: str) -> None:
        with pytest.raises(AppError) as refused:
            _step({}).setting_path(name)

        assert str(refused.value) == f"step 's': '{name}' is not a setting path."

    def test_the_resolved_value_at_a_path_or_nothing(self, _step: Any) -> None:
        from rey_lib.workflow.workflow_step import _ABSENT

        step = _step({"nested": {"deep": 1}, "tags": ["a", "b"]})

        assert step.setting_at(["nested", "deep"]) == 1
        assert step.setting_at(["tags", 1]) == "b"
        assert step.setting_at(["tags", 2]) is _ABSENT
        assert step.setting_at(["nested", 0]) is _ABSENT
        assert step.setting_at(["tags", "x"]) is _ABSENT
        assert step.setting_at(["limit"]) is _ABSENT

    def test_a_value_is_set_in_its_configured_settings_making_the_objects_on_the_way(
            self, _step: Any) -> None:
        step = _step({"tags": ["a"]})

        step.set_setting(["nested", "deep"], 5)
        step.set_setting(["tags", 0], "z")

        assert step.configured_settings == {"tags": ["z"], "nested": {"deep": 5}}
        assert step.settings == {"tags": ["a"]}

    @pytest.mark.parametrize(("path", "message"), [
        (["tags", 3], "step 's': 'tags[3]' names no list item."),
        (["limit", "deeper"], "step 's': 'limit.deeper' runs through a single value."),
    ])
    def test_a_path_that_cannot_be_set_is_refused_in_the_steps_words(
            self, _step: Any, path: list[Any], message: str) -> None:
        step = _step({"tags": ["a"], "limit": 2})

        with pytest.raises(AppError) as refused:
            step.set_setting(path, 1)

        assert str(refused.value) == message

    def test_a_value_is_cleared_a_key_goes_and_a_list_item_is_taken_out(self, _step: Any) -> None:
        step = _step({"limit": 2, "tags": ["a", "b", "c"], "nested": {"deep": 1}})

        step.clear_setting(["limit"])
        step.clear_setting(["tags", 1])
        step.clear_setting(["nested", "deep"])
        step.clear_setting(["nope", "deeper"])
        step.clear_setting(["tags", 9])

        assert step.configured_settings == {"tags": ["a", "c"], "nested": {}}

    def test_the_path_behaviour_is_the_steps_alone(self) -> None:
        import rey_lib.workflow.workflow_step as workflow_step

        for retired in ("_path_of", "_value_at", "_set_at", "_clear_at"):
            assert not hasattr(workflow_step, retired)
