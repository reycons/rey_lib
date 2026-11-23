"""rey_lib's architecture boundaries, asserted through the central authority.

Contract: rey_lib_architecture_policy.sgc.yaml

This repository declares its policy as data in repository_map.rules.yaml. The
generator produces the structural facts and rey_lib.repository_map.boundaries
evaluates the policy against them. This test invokes that one authority and
asserts the result; it encodes no rule, and it reads no source tree.

rey_lib owns both the map implementation and its own repository policy, so this
makes rey_lib a consumer of its own package. That self-consumption is
intentional and recorded in the contract. The alternative — a private checker
inside the repository that owns the shared one — is the second enforcement path
this whole architecture exists to avoid.

Only what the evidence model can prove is asserted here. Statements this
repository is genuinely bound by but the facts cannot demonstrate, such as "no
hard-coded paths", are listed in the contract as not claimed rather than
approximated with a rule that would look like enforcement.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rey_lib.repository_map import (
    LANGUAGE_EXTRACTORS,
    extract_executable_references,
    inventory_files,
    load_scan_rules,
)
from rey_lib.repository_map.boundaries import check_architecture_boundaries

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = REPO_ROOT / "repository_map.rules.yaml"


@pytest.fixture(scope="module")
def violations():
    """Return every architecture-boundary violation in this repository."""
    rules = load_scan_rules(RULES_PATH)
    files = inventory_files(REPO_ROOT, rules)
    references = []
    for record in files:
        if record.language not in LANGUAGE_EXTRACTORS:
            continue
        if not rules.extracts_facts_from(record):
            continue
        references.extend(
            extract_executable_references(REPO_ROOT / record.path, record.language, record.path)
        )
    return check_architecture_boundaries(rules, references=references, files=files)


def test_this_repository_declares_policy() -> None:
    """A framework nine repositories depend on should not be unjudged."""
    rules = load_scan_rules(RULES_PATH)

    assert rules.rules_for("architecture_rules"), "rey_lib declares no architecture policy."
    assert rules.declares_any_policy is True


def test_the_shared_framework_imports_no_application(violations) -> None:
    """rey_lib is depended upon by nine repositories and depends on none.

    Proves the import relationship only. It is a proxy for one dimension of
    "owns no application business logic" and is not that statement.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "shared_framework_imports_no_application"
    ]

    assert offenders == []


def test_logging_routes_through_the_logging_owner(violations) -> None:
    """Framework code obtains loggers through the rey_lib logging API.

    Five sites constructed a logger directly when this policy was declared and
    were corrected: control_utils, db/procedure_map, and three logs modules.
    record_enrichment uses a lazy in-function import because app_logger
    imports from it, which is the idiom this package already uses to reach a
    higher layer.

    The rule forbids the direct logging API only. print() is not a logging
    call: folder_maker._print_result writes a CLI summary to stdout and is
    untouched. That is a narrowed rule, not a widened exemption list.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "logging_routes_through_the_logging_owner"
    ]

    assert offenders == []


def test_run_identity_has_one_owner(violations) -> None:
    """The logging layer consumes a run identity and never mints one.

    One execution, one run_id, minted once in rey_lib.run.identity. A second
    minting site is how a process handle and a durable record end up describing
    one execution under two names, leaving a reader to correlate them by name
    and start time -- which is what the Console did before this.

    record_enrichment minted the run id when this policy was declared and was
    corrected: it now requires an identity the launch boundary already
    established, and no longer imports uuid at all.

    Scoped to the logging layer rather than to rey_lib, because uuid4
    legitimately produces error_id, message_id, operation_id, profile_id and
    approval_id elsewhere. A rule wide enough to catch those would need seven
    exemptions, which is the grandfather list this policy refuses to be.

    execution_records is exempt because it mints failure_record_id -- the
    identity of an error record, not of a run. A different owner, not an
    uncorrected site.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "run_identity_has_one_owner"
    ]

    assert offenders == []


def test_logging_does_not_reach_up_into_run(violations) -> None:
    """The layer chain runs downward, and the logging layer is below run.

    Runner -> rey_lib.run -> rey_lib.logs -> control_utils -> procedure map ->
    DB adapter -> database. rey_lib.run sits above rey_lib.logs, so logs
    importing run inverts the chain.

    One site did exactly that when this policy was declared and was corrected.
    Moving the minting out of record_enrichment left behind a resolve function
    that reached back up into rey_lib.run through a lazy import -- the smallest
    change that moved the owner, and an upward call all the same. It is now
    require_run_id: identity is established at the launch boundary and arrives
    on the context, rather than being fetched from below at write time.

    The inversion is not only a rule: importing rey_lib.run from a logs module
    raises ImportError, because rey_lib.run.state imports rey_lib.logs. The
    guard names the direction that the cycle would otherwise report as an
    accident.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "logging_does_not_reach_up_into_run"
    ]

    assert offenders == []


def test_control_is_reached_only_through_logs(violations) -> None:
    """Control is the control database, and holding it is how control is reached.

    logs owns persistence orchestration; control owns the database operations
    behind it. The hop between them is the architecture, not overhead: it is
    what keeps a change of run store localized, and what stops an application
    recording a run straight into the control database.

    The boundary moved to construction when the procedural surface became one
    object. The earlier version of this rule named the five run/batch/step/event
    functions; as methods they can no longer be matched that way, because a
    call on a local variable is matched by that variable's name rather than by
    the owner. Taking the object is the single point every use passes through.

    That widens it, and the widening is real rather than incidental: Control
    also carries artifacts, contracts and config snapshots, which this boundary
    has no opinion about. None has a production caller today, so the rule costs
    nothing now and will fire on the first one -- the review this policy asks
    for, not a failure.

    Scoped to rey_lib because this policy governs this repository. The same
    prohibition on applications, the Runner, workflow and pipeline code is not
    enforceable from here and belongs in each repository's own rules.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "control_is_reached_only_through_logs"
    ]

    assert offenders == []


def test_connections_are_opened_only_by_connection(violations) -> None:
    """A database handle is created in one place.

    One Connection per configured connection, shared by every consumer that
    names it. Opening directly is how that is undone: the caller gets a second
    handle to the same database and neither holder knows about the other, which
    is the state this objectification removed.

    DBAdapter.get_connection is deliberately kept. Connection is built on it,
    so the rule names its single legitimate caller instead of deleting the
    mechanism -- a boundary, not a removal.

    Eleven production sites called it directly when this policy was declared
    and were migrated: file_loader, control, rey_loader, rey_db_admin,
    rey_console and console_next. The four outside this repository are guarded
    by their own tests, since this policy only reaches rey_lib.

    The rejection writer was the last deferred caller; it resolves the
    configured Connection like everything else now (backlog 751), so nothing
    outside the implementation layer is exempt.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "connections_are_opened_only_by_connection"
    ]

    assert offenders == []


def test_the_exemption_list_names_only_the_implementation_layer() -> None:
    """The exemptions are exactly the modules that cannot route through themselves.

    Guards the failure mode this policy is most likely to suffer: an exemption
    list quietly growing until the rule holds by construction. There is exactly
    one logging infrastructure boundary: app_logger.py, the canonical one
    (backlog logging.app_logger_canonical_object).
    """
    rules = load_scan_rules(RULES_PATH)
    logging_rule = next(
        rule
        for rule in rules.rules_for("architecture_rules")
        if rule.rule_id == "logging_routes_through_the_logging_owner"
    )

    assert logging_rule.allowed_path_globs == ("rey_lib/logs/app_logger.py",)


def test_the_test_suite_is_outside_the_logging_rule_scope() -> None:
    """A test asserting logging behaviour must construct a logger.

    That is not architectural drift, so tests are out of scope by path rather
    than by exemption — which keeps the exemption list meaningful.
    """
    rules = load_scan_rules(RULES_PATH)
    logging_rule = next(
        rule
        for rule in rules.rules_for("architecture_rules")
        if rule.rule_id == "logging_routes_through_the_logging_owner"
    )

    assert logging_rule.scope_path_globs == ("rey_lib/*",)


def test_the_logging_rule_forbids_the_logging_api_not_program_output() -> None:
    """print() is not a logging call and is deliberately outside this rule.

    Python logging is an event-recording system whose handlers route records to
    a configured destination; CLI output is a separate channel. The rule as
    first written forbade both, which would have moved folder_maker's summary
    off stdout. Pinned so print does not drift back in as a logging concern —
    whether library code may print at all is a separate policy question this
    rule does not answer.
    """
    rules = load_scan_rules(RULES_PATH)
    logging_rule = next(
        rule
        for rule in rules.rules_for("architecture_rules")
        if rule.rule_id == "logging_routes_through_the_logging_owner"
    )

    assert logging_rule.forbidden_target_globs == ("logging.getLogger",)


def test_cli_output_in_folder_maker_prints_its_report_and_reports_errors_where_caught() -> None:
    """_print_result writes its whole report; each failure is an AppError (rule 79).

    The created/existed/errors sections are the tool's product and stay on
    stdout, written explicitly (rule stdout_is_written_explicitly, #1053). Each
    failure was reported through AppError.report where it was caught, so the
    written section is not a second ERROR path.
    """
    import inspect

    from rey_lib.installation import folder_maker

    source = inspect.getsource(folder_maker._print_result)

    assert source.count("sys.stdout.write(") == 6
    assert " print(" not in source
    assert "file=sys.stderr" not in source
    assert "_logger.error(" not in source
    for catcher in (folder_maker._ensure_dir, folder_maker._ensure_gitkeep,
                    folder_maker._ensure_yaml, folder_maker._ensure_env_template):
        assert ".report(" in inspect.getsource(catcher)


def test_the_file_family_does_not_reach_into_the_load(violations) -> None:
    """A load is not a file concern, and the direction is what says so.

    ``load`` reaches into ``files``, ``db`` and ``data``; none of them reaches
    back. Without this the extraction would decay the way it arose -- a file
    module importing the load it used to contain, one convenience at a time,
    until the package that owns files owns loading again.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "the_file_family_does_not_reach_into_the_load"
    ]

    assert offenders == []


def test_shared_data_contracts_name_no_implementation_family(violations) -> None:
    """The contracts both endpoint families answer sit below both of them.

    Not hypothetical. ``DataTransform`` raised ``DataFileStructureError``
    while that error was defined under ``files/``, so the shared layer
    imported one implementation family in order to describe a failure that
    belongs to neither. Moving the error into ``data`` is what made this rule
    true, and this is what keeps it true.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == "shared_data_contracts_name_no_implementation_family"
    ]

    assert offenders == []


_DATABASE_RULE = "higher_layers_reach_the_database_through_canonical_objects"

#: Every path the database rule allows, and why. Temporary entries name the
#: backlog row that removes them; the list must equal the rule's
#: allowed_path_globs exactly, so an exception cannot be added without a row
#: and cannot outlive its removal unnoticed (backlog 754, gate 2).
_DATABASE_ALLOWANCES = {
    "rey_lib/db/*": "permanent: the primitive layer and the canonical database objects",
    "rey_lib/repository_map/indexed_database_object.py":
        "permanent: IndexedDatabaseObject is the canonical code_index.database_object",
    "rey_lib/repository_map/bridge_index.py": "backlog 270/541: promotion CALLs via execute_sql",
    "rey_lib/repository_map/code_index_database.py":
        "backlog 270/541: promotion CALLs via execute_sql",
    "rey_lib/repository_map/database_index.py": "backlog 270/541: promotion CALLs via execute_sql",
}


def _database_rule():
    """The database rule as this repository declares it."""
    rules = load_scan_rules(RULES_PATH)
    return rules, next(
        rule for rule in rules.rules_for("architecture_rules") if rule.rule_id == _DATABASE_RULE
    )


def test_higher_layers_reach_the_database_through_canonical_objects(violations) -> None:
    """No import, construction or primitive call of DBAdapter, and no provider
    module, above the canonical objects (rules 82 and 83; backlog 754).

    The canonical objects use DBAdapter; everything else uses them. The
    allowances are the primitive layer, one canonical owner outside it, and
    debt pinned to the rows that remove it.
    """
    offenders = [
        f"{v.source_path}:{v.source_line} -> {v.callee}"
        for v in violations
        if v.rule_id == _DATABASE_RULE
    ]

    assert offenders == []


def test_the_database_rule_allows_only_what_is_pinned() -> None:
    """Shrink-only: adding an exception means naming its row here."""
    _rules, rule = _database_rule()

    assert sorted(rule.allowed_path_globs) == sorted(_DATABASE_ALLOWANCES)
    for path, reason in _DATABASE_ALLOWANCES.items():
        assert reason.startswith(("permanent: ", "backlog ")), path


def test_the_database_rule_catches_a_bypass_and_spares_the_owners(tmp_path: Path) -> None:
    """Not vacuous: a bypass in a higher layer is caught; the canonical
    objects and an unrelated receiver are not."""
    rules, _rule = _database_rule()
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from rey_lib.db.db_adapter import DBAdapter\n"
        "from rey_lib.db import duckdb_utils\n"
        "from rey_lib.db.database_objects import DatabaseTable\n"
        "\n"
        "def write(self, conn, identity, rows):\n"
        "    self._adapter.bulk_insert(conn, 's', 't', rows, ['a'])\n"
        "    DBAdapter().execute_sql(conn, 'SELECT 1', {}, 'no_return')\n"
        "    duckdb_utils.get_connection()\n"
        "    DatabaseTable.bulk_insert(conn, identity, rows, ['a'])\n"
        "    self._registry.provider('x')\n",
        encoding="utf-8",
    )
    references = extract_executable_references(probe, "Python", "rey_lib/load/probe.py")

    caught = {
        v.callee for v in check_architecture_boundaries(rules, references=references)
        if v.rule_id == _DATABASE_RULE
    }

    assert {"self._adapter.bulk_insert", "DBAdapter", "duckdb_utils.get_connection"} <= caught
    assert "rey_lib.db.db_adapter.DBAdapter" in caught
    assert not {"DatabaseTable.bulk_insert", "self._registry.provider"} & caught


def test_obsolete_run_state_and_evidence_modules_cannot_be_imported():
    import importlib
    import pytest

    for name in ("rey_lib.run.state", "rey_lib.logs.evidence_projection"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(name)


def test_obsolete_run_report_exports_have_no_callable_compatibility_path():
    import importlib

    evidence = {
        "log_file_metadata", "read_jsonl_records", "read_jsonl_file_record_page",
        "build_jsonl_event_table", "normalize_artifacts", "build_artifact_manifest_entries",
        "group_artifacts_by_producer", "read_run_log_sections", "project_run_log",
        "run_summary", "runs_in_run_log", "discover_runs", "get_run_section",
        "get_run_file_reference", "render_execution_view", "render_files_view",
        "render_results_view", "render_summary_view", "render_error_warning_view",
        "render_run_view", "format_jsonl_records",
    }
    for module in (importlib.import_module("rey_lib.logs"), importlib.import_module("rey_lib.logs.log_utils")):
        for name in evidence:
            assert name not in module.__all__
            assert not callable(getattr(module, name, None))
    module = importlib.import_module("rey_lib.run")
    for name in ("SUPPORTED_STATES", "run_sections", "execution_records", "plan_app", "plan_index",
                 "scoped_plan", "progress", "current_step", "metrics", "execution_state",
                 "log_reference", "status_of"):
        assert name not in module.__all__
        assert not hasattr(module, name)


def test_old_run_summary_function_call_fails_instead_of_using_an_alias(tmp_path):
    import pytest
    from rey_lib.logs import run_summary

    # The still-required summary primitives module is not the retired function.
    with pytest.raises(TypeError):
        run_summary(tmp_path / "run.jsonl")
