"""Tests for the canonical LLM package builder
(SGC_Rey_Lib_Canonical_LLM_Package_And_Contract_Evidence).

The builder owns one provider-neutral package shape: analysis, contract, inputs,
and execution_context, with the contract kept structurally separate from inputs
and inputs always an ordered collection.
"""

from __future__ import annotations

import json

from pathlib import Path
from types import SimpleNamespace

from rey_lib.encryption import sha256_file
from rey_lib.analysis.package import (
    LlmPackageContract,
    LlmPackageInput,
    build_package,
    read_input,
)


def _contract() -> LlmPackageContract:
    return LlmPackageContract(path="/contracts/x.md", hash="c0ffee", content="RULES")


# TEST-001
def test_build_canonical_package_with_one_input() -> None:
    """One input: all four sections exist, one entry, contract stays separate."""
    package = build_package(
        analysis={"name": "file_profile_to_loader_config", "run_id": "r1"},
        contract=_contract(),
        inputs=[LlmPackageInput(source_path="/in/profile.json", content={"a": 1})],
        execution_context={"run_id": "r1", "app": "rey_analyzer"},
    )
    assert set(package) == {"analysis", "contract", "inputs", "execution_context"}
    assert package["analysis"]["name"] == "file_profile_to_loader_config"
    assert package["contract"] == {
        "path": "/contracts/x.md", "name": "", "hash": "c0ffee", "content": "RULES",
    }
    assert isinstance(package["inputs"], list)
    assert len(package["inputs"]) == 1
    # The contract is never one of the inputs.
    assert all("contract" not in entry for entry in package["inputs"])
    assert package["inputs"][0]["source_path"] == "/in/profile.json"


# TEST-002
def test_build_canonical_package_with_multiple_ordered_inputs() -> None:
    """The generic builder supports one_or_more inputs and preserves order.

    This is a rey_lib capability test; no analyzer execution path is involved.
    """
    inputs = [
        LlmPackageInput(source_path="/in/a.json", content="A", name="first"),
        LlmPackageInput(source_path="/in/b.json", content="B", name="second"),
        LlmPackageInput(source_path="/in/c.json", content="C", name="third"),
    ]
    package = build_package(
        analysis="multi", contract=_contract(), inputs=inputs,
    )
    assert [entry["name"] for entry in package["inputs"]] == ["first", "second", "third"]
    assert [entry["source_path"] for entry in package["inputs"]] == [
        "/in/a.json", "/in/b.json", "/in/c.json",
    ]
    # Still exactly one contract, still separate.
    assert package["contract"]["hash"] == "c0ffee"


def test_inputs_is_always_a_collection_even_when_empty() -> None:
    """inputs is a list invariant, never a scalar or None."""
    package = build_package(analysis="a", contract=_contract(), inputs=[])
    assert package["inputs"] == []


def test_package_construction_is_deterministic() -> None:
    """Equivalent ordered inputs and metadata produce an equal package."""
    kwargs = dict(
        analysis={"name": "a", "run_id": "r"},
        contract=_contract(),
        inputs=[LlmPackageInput(source_path="/in/a", content="A", input_hash="h")],
        execution_context={"run_id": "r"},
    )
    assert build_package(**kwargs) == build_package(**kwargs)


def test_optional_evidence_fields_appear_only_when_populated() -> None:
    """A bare input carries only the minimum fields; evidence fields when known."""
    bare = build_package(
        analysis="a", contract=_contract(),
        inputs=[LlmPackageInput(source_path="/in/a", content="A")],
    )["inputs"][0]
    assert set(bare) == {"source_path", "content"}

    evidenced = build_package(
        analysis="a", contract=_contract(),
        inputs=[LlmPackageInput(
            source_path="/in/a", content="A", input_hash="h",
            artifact_id="art-1", media_type="application/json", name="profile",
        )],
    )["inputs"][0]
    assert evidenced["input_hash"] == "h"
    assert evidenced["artifact_id"] == "art-1"
    assert evidenced["media_type"] == "application/json"
    assert evidenced["name"] == "profile"


def test_read_input_uses_shared_file_utilities(tmp_path: Path) -> None:
    """read_input composes shared primitives rather than adding a layer.

    Content comes from rey_lib.files, the digest from rey_lib.encryption.
    """
    source = tmp_path / "profile.json"
    source.write_text('{"columns": ["a", "b"]}', encoding="utf-8")

    entry = read_input(source, name="profile", media_type="application/json")
    assert entry.source_path == str(source)
    assert entry.content == '{"columns": ["a", "b"]}'
    # The shared digest primitive, not a re-implementation.
    assert entry.input_hash == sha256_file(source)
    assert entry.name == "profile"

    # It composes into a package as one input.
    package = build_package(analysis="a", contract=_contract(), inputs=[entry])
    assert package["inputs"][0]["input_hash"] == sha256_file(source)


def test_builder_does_not_invoke_a_provider() -> None:
    """The builder is pure assembly: it imports no provider/runner/orchestration."""
    import ast

    import rey_lib.analysis.package as pkg

    tree = ast.parse(Path(pkg.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    # File utilities only — never the provider, runner, adapters, or analysis layer.
    assert "rey_lib.files" in imported
    # The retired names and the paths that replaced them: building a package
    # never invokes a model.
    for forbidden in ("rey_lib.llm.runner", "rey_lib.llm.adapters",
                      "rey_lib.llm.providers", "rey_lib.llm.llm_utils",
                      "rey_lib.analysis.execution", "rey_lib.ai"):
        assert forbidden not in imported, forbidden


# --- The log-analysis package AI records (TEST-008, #1305) ---------------------
# The package the finalization stage used to write is now the AI's own evidence,
# built at the run from the task it executes: the contract beside the record it
# was sent, in the structure the stage wrote. Still not the canonical shape.

def _task(contract_body: str = "contract:\n  name: rey_log_interpreter\n") -> SimpleNamespace:
    return SimpleNamespace(instruction_key="log_interpreter", contract_key="rey_log_interpreter",
                           contract_version="1.3.1", contract_body=contract_body)


def test_the_log_package_carries_the_contract_beside_the_situation() -> None:
    """The package AI records pairs the task's contract (``instructions``) with the
    record it was sent (``source``), named as the application named it (#1305)."""
    from rey_lib.ai.evidence import package_of

    package = package_of(_task(), {"record_type": "RESULTS_SUMMARY", "summary": "..."},
                         "RESULTS_SUMMARY", runtime=None)

    assert set(package) == {"analysis_name", "source_record_type", "instructions", "source",
                            "task_id", "task_key", "model_identifier", "execution_mechanism",
                            "profile_key", "effort"}
    assert package["task_id"] == ""
    # The engine as resolved (#1742): this stand-in names no profile and passes no effort.
    assert (package["profile_key"], package["effort"]) == ("", None)
    assert package["task_key"] == ""
    assert package["model_identifier"] == ""
    assert package["execution_mechanism"] == ""
    assert package["analysis_name"] == "log_interpreter"
    assert package["instructions"]["contract"] == {"name": "rey_log_interpreter"}
    assert package["source"] == {"record_type": "RESULTS_SUMMARY", "summary": "..."}
    # Still not the canonical shape.
    assert "contract" not in package
    assert "inputs" not in package
    assert "execution_context" not in package


def test_a_contract_declaring_no_references_has_no_references_key() -> None:
    """Nothing declared, so nothing resolved -- and no empty key invented for it."""
    from rey_lib.ai.evidence import package_of

    package = package_of(_task(), {"record_type": "RESULTS_SUMMARY"}, "RESULTS_SUMMARY",
                         runtime=None)

    assert "references" not in package


def test_legacy_and_canonical_packages_are_distinct_shapes() -> None:
    """The two representations are intentionally different structures."""
    from rey_lib.ai.evidence import package_of

    legacy = package_of(_task(), {"record_type": "RESULTS_SUMMARY"}, "RESULTS_SUMMARY",
                        runtime=None)
    canonical = build_package(
        analysis="a", contract=LlmPackageContract(path="/c", hash="h", content="R"),
        inputs=[LlmPackageInput(source_path="/s", content="X")],
    )
    assert set(legacy) != set(canonical)


def test_log_package_module_has_no_canonical_downconvert_adapter() -> None:
    """No ceremonial build-canonical-then-restate-legacy adapter is introduced."""
    from pathlib import Path

    import rey_lib.logs.llm_package as legacy_module

    source = Path(legacy_module.__file__).read_text(encoding="utf-8")
    # The log path does not import or route through the canonical builder.
    assert "rey_lib.llm.package" not in source
    assert "build_package" not in source


# --- Shared record recognition (REQ-006 / TEST-006) --------------------------

def test_llm_contract_and_context_project_into_results_by_type(run_log, tmp_path: Path) -> None:
    """LLM_CONTRACT and LLM_CONTEXT are recognized as result evidence by type.

    Recognized without a record_group so they are correlatable to their analysis
    (SGC_Rey_Lib_Canonical_LLM_Package_And_Contract_Evidence, REQ-006).
    """
    import json



    records = [
        {"record_type": "RUN_START", "record_group": "execution",
         "run_id": "r1", "run_timestamp": "20260716_000000"},
        {"record_type": "LLM_CONTRACT", "run_id": "r1",
         "analysis_name": "a", "contract_path": "/c.md", "contract_hash": "h"},
        {"record_type": "LLM_CONTEXT", "run_id": "r1",
         "analysis_name": "a", "payload": {"x": 1}},
        {"record_type": "RUN_COMPLETE", "record_group": "execution",
         "run_id": "r1", "run_timestamp": "20260716_000000",
         "status": "success", "timestamp": "2026-07-16T00:00:01+00:00"},
    ]
    log = tmp_path / "run.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    observed_records = [json.loads(line) for line in Path(log).read_text(encoding="utf-8").splitlines() if line.strip()]
    result_types = [
        r["record_type"]
        for r in run_log._run_log_sections(observed_records)["results"]["records"]
    ]
    assert "LLM_CONTRACT" in result_types
    assert "LLM_CONTEXT" in result_types
