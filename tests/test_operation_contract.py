"""The operation contract check and review (backlog 939).

A workflow operation publishes a JSON Schema 2020-12 contract_definition and a
contract_sample conforming to it. The check refuses an unusable contract when a
registration loads; the review splits what live settings break into unsupported
keys (tolerated) and violations (refused).
"""

from __future__ import annotations

from typing import Any

import pytest

from rey_lib.config.applications import (
    ApplicationCapability, ApplicationContract, ApplicationOperation, _capabilities, _operations,
)
from rey_lib.errors.error_utils import ConfigError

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
