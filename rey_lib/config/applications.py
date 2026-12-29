"""Applications, as the runtime objects the estate's other collections already are.

``ctx.tools``, ``ctx.connections`` and ``ctx.data_sources`` are canonical
collections: configuration declares them, the load resolves them once, and every
consumer projects what it needs from the result. Applications were the exception -- each reader re-entered
the registry, re-normalized whatever shape it found, and re-resolved dynamic
choices on every call, against one application named in a branch.

This is the construction that makes an application the same kind of thing. It
runs once in the common startup bootstrap, after Control is available, and what it produces is what the tree,
the opening path and execution read.

**Database declaration in, object out.** The common bootstrap supplies the
installation rows after Control is available; ctx carries application handles only. A parameter that declares where its choices come from has that
declaration *consumed*: the object carries the resolved values and not the
instruction that produced them, so nothing downstream can resolve a second time
or resolve differently.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from rey_lib.config.config_namespace import Namespace
from rey_lib.config.config_paths import PathResolver, _apply_path_resolver
from rey_lib.config.operation_contract import settings_shape, settings_variant
from rey_lib.config.registration import REGISTRATION_GROUP, discover_registrations
from rey_lib.errors.error_utils import ConfigError
from rey_lib.logs import AppLogger
from rey_lib.requester import Requester

if TYPE_CHECKING:
    from rey_lib.workflow.engine import StepResult

__all__ = [
    "Application",
    "ApplicationCapability",
    "ApplicationContract",
    "ApplicationCommand",
    "ApplicationCommandParameter",
    "ApplicationMode",
    "ApplicationModeGroup",
    "ApplicationOperation",
    "ApplicationParameterGroup",
    "INVOCATION_HOSTED",
    "INVOCATION_RUN",
    "JSON_VALUE_TYPE",
    "allowed_values",
    "build_applications",
    "configured_application",
    "hosted_command",
]

#: The value type of a parameter that carries one governed structured value
#: (#1143). Transported as one canonical JSON argument; what the structure means
#: is the receiving application's to validate.
JSON_VALUE_TYPE = "json"

#: How a command may be invoked (#1166, #1223): ``run`` -- an ordinary command the
#: execution service and the application runner start; ``hosted`` -- it needs
#: the attached app channel of ``LaunchedApp.launch``, so the runner does not
#: offer it. A hosted command exposes the reusable multi-object hosting contract
#: (rey_lib.run.HostedObjects: open / projection / release over its channel);
#: how long an instance is retained is the invoking context's, never the
#: command's. Declared per command; absent means ``run``.
INVOCATION_RUN = "run"
INVOCATION_HOSTED = "hosted"
_INVOCATIONS = frozenset({INVOCATION_RUN, INVOCATION_HOSTED})

_log = AppLogger(__name__)

#: Rule 46 records of an application's own IO (backlog 3256): what is being
#: attempted, and why it was refused. Paths locate it; content is never logged.
_ATTEMPTING = "Application %s attempting %s: path=%s"
_ATTEMPTING_PAIR = "Application %s attempting %s: source=%s target=%s"
_REFUSED = "Application %s refused: reason=%s path=%s"

#: Where a parameter's choices may be resolved from, and how each collection
#: becomes option values.
#:
#: Closed on purpose. This is not an attribute lookup on ctx: a source nobody
#: implemented is a configuration fault worth seeing at load, not an empty
#: dropdown discovered later. Each entry earns its place when a declaration
#: actually needs it, and each says how a member becomes a value -- the answer
#: the Console's enrichment already gave, kept rather than reinvented.
_CHOICE_SOURCES: dict[str, str] = {
    "tools": "tools",
    "connections": "connections",
    # Every connection that is a database (backlog 673). ``connections`` keeps
    # meaning every provider; a parameter that can only name a database asks
    # for this one.
    "database_connections": "connections",
    # Every HTTP connection, selected positively (backlog 668).
    "http_connections": "connections",
    "data_sources": "data_sources",
}

#: The empty form of each collection a choice source reads, as it is written:
#: a list, except ``tools``, which is a mapping of groups (backlog 293).
_EMPTY_COLLECTION: dict[str, Any] = {"tools": {}}


def with_choice_collections(raw: dict[str, Any]) -> dict[str, Any]:
    """The configuration with every choice-source collection present, empty where undeclared.

    A registration is the same in every installation; the collections its
    choices read are per installation. One that an installation does not
    declare is therefore ordinary, and is answered as an empty collection --
    so a collection MISSING from the context still means one thing only: it
    was read before it was built (backlog 293).

    Args:
        raw: The assembled configuration, before it is wrapped as the context.

    Returns:
        The same configuration with each collection set where it was absent.
        A declared collection is never touched.
    """
    filled = dict(raw)
    for collection in sorted(set(_CHOICE_SOURCES.values())):
        if filled.get(collection) is None:
            empty = _EMPTY_COLLECTION.get(collection, [])
            filled[collection] = type(empty)()
    return filled


#: Sources ANSWERED AT RUNTIME rather than read from a collection on ctx, each
#: given the context: the choices are what the runtime answers, not what an
#: installation's YAML lists.
_REGISTRY_CHOICES: dict[str, Any] = {
    "http_operations": lambda ctx: _http_operations(ctx),
}


def _http_operations(ctx: Any) -> tuple[str, ...]:
    """The installation's enabled HTTP operations, as the control database holds them (813).

    A runtime without a control database offers none: absence of control is an
    ordinary state (``open_shared_control``), and a transform that names an
    operation is refused where it resolves, not where its choices are listed.
    """
    control = getattr(ctx, "shared_control", None)
    if control is None:
        return ()
    return tuple(
        str(job["adapter_key"])
        for job in control.http_operation(ctx.installation.name)
        if job.get("is_enabled")
    )


def _database_members(members: Any) -> list[Any]:
    """The connections[] records that are databases."""
    from rey_lib.db.connection import is_database_connection  # noqa: PLC0415

    return [member for member in (members or []) if is_database_connection(member)]


def _http_members(members: Any) -> list[Any]:
    """The connections[] records that are HTTP connections."""
    from rey_lib.db.connection import is_http_connection  # noqa: PLC0415

    return [member for member in (members or []) if is_http_connection(member)]


#: The sources that offer a SUBSET of their collection, and the selection.
_CHOICE_FILTERS: dict[str, Any] = {
    "database_connections": _database_members,
    "http_connections": _http_members,
}


@dataclass(frozen=True)
class ApplicationMode:
    """One alternative within a mode group.

    ``icons`` names the marks that stand for this alternative, in the order they
    are drawn. A TUPLE because one alternative can be a sequence: a load shape is
    a movement, and the pair of ends with an arrow between them is what says
    which movement it is.

    Names only, and never markup. What the marks look like belongs to the surface
    that draws them, which resolves a name through its own icon library; a
    distribution supplying artwork is refused everywhere in this estate.

    Declaring none is ordinary. The label is what the alternative IS, and a
    surface with no glyph to draw falls back to it.
    """

    name: str
    label: str = ""
    icons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplicationModeGroup:
    """One exclusive choice a command offers, and the alternatives it holds.

    A command whose parameters are alternatives -- load this one file to a
    configured destination, or to a named table, or load every configured
    source -- can only express that as a runtime refusal today. Declaring it
    lets a surface offer the shapes instead of offering every field at once and
    rejecting the combination afterwards.
    """

    name: str
    label: str = ""
    default: str = ""
    modes: tuple[ApplicationMode, ...] = ()


@dataclass(frozen=True)
class ApplicationCommandParameter:
    """One declared parameter of one command.

    ``possible_values`` is resolved: either stated outright by the declaration
    or read from the collection the declaration named, once, while this object
    was built. Which of the two it was is deliberately not recorded -- a
    consumer sees values, and has nothing to re-resolve with.

    ``mode_membership`` and ``required_when`` map a **group name** to the modes
    of that group. The group is named because ``mode_groups`` is plural and two
    groups may each declare a mode of the same name; a bare list would say
    nothing about which group it meant.

    Empty ``mode_membership`` means the parameter is always active, which is
    what every parameter declared before this existed carries.

    ``required_when`` is separate from ``required`` rather than a conditional
    reading of it. ``required`` keeps its global, unconditional meaning for
    every consumer -- including ones that have never heard of modes, such as
    the Console's application inventory -- so no reader can see ``required``
    true without that being true in every mode.
    """

    name: str
    value_type: str = ""
    required: bool = False
    description: str = ""
    positional: bool = False
    possible_values: tuple[str, ...] = ()
    #: Retained by the owner so a live opening can refresh its governed choices.
    _choice_source: str = field(default="", repr=False, compare=False)
    #: Which modes this parameter belongs to, keyed by mode group. Membership
    #: is a conjunction: every declared group must be on one of its named
    #: modes for the parameter to be active.
    mode_membership: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: The modes in which this parameter must have a value, keyed the same way.
    required_when: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: What an empty control says it would do. For a choice, the label of the
    #: empty option an optional parameter is given.
    placeholder: str = ""
    #: Where a surface draws it: with the other fields, or beside the action
    #: that runs the command. An execution mode is not part of what is being
    #: defined, and saying so is the declaration's business, not the reader's.
    placement: str = "form"
    #: Which of a load's OBJECTS this parameter configures: ``source``,
    #: ``transform``, ``destination``, or nothing.
    #:
    #: THE ONE THING THE OTHER FIELDS CANNOT SAY. ``mode_membership`` says
    #: which SHAPE a parameter belongs to and ``placement`` says WHERE it is
    #: drawn; neither says which part of a load it describes. Once a source may
    #: be a file or a connection-and-statement, a flat list of names cannot --
    #: ``connection`` is ambiguous on its face.
    #:
    #: IT WAS ``endpoint``, and the name was too narrow. A load composes three
    #: objects -- source, transform, destination -- and a transform is not an
    #: END of anything. Naming two of three was a field that could not hold
    #: the middle one.
    #:
    #: EMPTY IS A REAL ANSWER, not an omission to be guessed at. A parameter
    #: that is not one end of anything says nothing, and a surface that finds
    #: some of a command's parameters declaring an end and some not has an
    #: incomplete declaration in front of it -- which stays visible rather than
    #: being absorbed into a model that cannot hold it.
    load_object: str = ""

    def arguments(self, value: Any, owner: str) -> list[str]:
        """This parameter's published command-line form of its one semantic value.

        The one rule both scopes share (:meth:`ApplicationCommand.arguments` for a
        command's parameters, :meth:`Application._application_arguments` for the
        application's own). A positional parameter gives its value; ``True`` gives
        ``--name``; a false or empty value gives nothing; any other value gives
        ``--name value``. A ``json`` parameter (``JSON_VALUE_TYPE``, #1143) is given
        whenever its value is not None, as ONE argument by canonical JSON
        serialization -- never ``str()`` or a Python repr.

        Args:
            value: The semantic value, or None where none was given.
            owner: What declares this parameter, as its refusals name it
                (``command 'dump'``).

        Raises:
            ConfigError: When a required parameter has no value, or a json
                parameter's value cannot be serialized as JSON.
        """
        if self.value_type == JSON_VALUE_TYPE:
            if value is None:
                if self.required:
                    raise ConfigError(f"{owner} requires '{self.name}'.")
                return []
            try:
                rendered = json.dumps(
                    value, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                )
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"{owner} parameter '{self.name}' takes "
                    f"JSON, and its value cannot be serialized: {exc}"
                ) from exc
            return [rendered] if self.positional else [f"--{self.name}", rendered]
        given = value is not None and value != "" and str(value).lower() != "false"
        if not given:
            if self.required:
                raise ConfigError(f"{owner} requires '{self.name}'.")
            return []
        if self.positional:
            return [str(value)]
        if value is True or str(value).lower() == "true":
            return [f"--{self.name}"]
        return [f"--{self.name}", str(value)]


@dataclass(frozen=True)
class ApplicationParameterGroup:
    """Parameters the parser treats together, at the scope that declares them.

    The members are named, and each is an ordinary parameter of the same scope:
    an application's own parameters for a group under ``cli``, one command's for
    a group under that command. ``mutually_exclusive`` with ``required`` false
    is at most one member; with ``required`` true, exactly one -- what argparse's
    ``add_mutually_exclusive_group(required=...)`` enforces (backlog 940).
    """

    name: str
    description: str = ""
    mutually_exclusive: bool = False
    required: bool = False
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplicationCommand:
    """One command an application exposes, and what it takes."""

    name: str
    description: str = ""
    parameters: tuple[ApplicationCommandParameter, ...] = ()
    mode_groups: tuple[ApplicationModeGroup, ...] = ()
    parameter_groups: tuple[ApplicationParameterGroup, ...] = ()
    #: How it is invoked: ``run`` or ``hosted`` (``INVOCATION_*``, #1166).
    invocation: str = INVOCATION_RUN
    #: For a hosted command, the opening kinds it accepts (#1218, #1141): the
    #: hosting application's own declaration of what it opens and hosts, from
    #: which an opening of that kind reaches it. A kind binds the opening to this
    #: host; it is not an identity and does not establish that what is opened is
    #: a governed subject. Empty for a ``run`` command.
    hosted_subject_kinds: tuple[str, ...] = ()

    def arguments(self, inputs: Mapping[str, Any]) -> list[str]:
        """This command's published command-line form of its semantic inputs.

        A published parameter's input is keyed by its name with ``-`` read as
        ``_`` (``workflow_id`` for ``workflow-id``). In published order: a
        positional parameter gives its value; ``True`` gives ``--name``; a false
        or empty value gives nothing; any other value gives ``--name value``.

        A ``json`` parameter (``JSON_VALUE_TYPE``, #1143) carries one structured
        value: given whenever its input is not None, and rendered as ONE
        argument by canonical JSON serialization -- never ``str()`` or a
        Python repr. Only that it is valid JSON is checked here; what it means
        is the receiving application's.

        Raises:
            ConfigError: When an input names no parameter this command
                publishes, a required parameter has no value, or a json
                parameter's value cannot be serialized as JSON.
        """
        by_input = {one.name.replace("-", "_"): one for one in self.parameters}
        unpublished = sorted(set(inputs) - set(by_input))
        if unpublished:
            raise ConfigError(
                f"command '{self.name}' publishes no parameter for "
                f"{', '.join(unpublished)}."
            )
        arguments: list[str] = []
        for key, parameter in by_input.items():
            arguments += parameter.arguments(inputs.get(key), f"command '{self.name}'")
        return arguments


#: The dialect every published contract is written in.
_DIALECT = "https://json-schema.org/draft/2020-12/schema"

#: The workflow operation every Python application publishing workflow operations receives
#: from the bootstrap beside its own (backlog 3278); no application declares it.
_CREATE_FOLDER: dict[str, Any] = {
    "name": "create_folder",
    "description": "Create a folder and its missing parents; keep an existing one.",
    "contract_definition": {
        "$schema": _DIALECT,
        "type": "object",
        "properties": {"path": {"type": "string", "description": "The folder created."}},
        "required": ["path"],
        "additionalProperties": False,
    },
    "contract_sample": {"path": ""},
}


class ApplicationContract(ABC):
    """What an application publishes under a JSON Schema contract (#2522): the declaration
    of an operation and of a capability.

    It owns, once, what a published contract is and what it says of a value: whether its
    definition is usable (:meth:`check`), every way a value violates it
    (:meth:`violations`) and which of those are keys it does not support
    (:meth:`review`). The dialect is JSON Schema 2020-12. Each declaration states its schema
    as :attr:`contract`, from the public field it has always carried, and states beside it
    what only it publishes.
    """

    @property
    @abstractmethod
    def contract(self) -> Any:
        """The JSON Schema the declaration publishes, as its own field holds it."""

    def check(self, label: str) -> None:
        """Refuse a definition that is not a JSON Schema 2020-12 object.

        Args:
            label: Names what publishes it in a refusal, e.g. ``file_operator.file.text``.

        Raises:
            ConfigError: The definition is not a JSON object, names another dialect, or is
                not valid JSON Schema 2020-12.
        """
        definition = self.contract
        if not isinstance(definition, Mapping):
            raise ConfigError(f"Operation '{label}' publishes no contract_definition object.")
        dialect = definition.get("$schema", _DIALECT)
        if dialect != _DIALECT:
            raise ConfigError(
                f"Operation '{label}' contract_definition declares $schema {dialect!r}; "
                f"contracts are JSON Schema 2020-12 ({_DIALECT})."
            )
        try:
            Draft202012Validator.check_schema(definition)
        except SchemaError as exc:
            raise ConfigError(
                f"Operation '{label}' contract_definition is not valid JSON Schema: {exc.message}"
            ) from exc

    def findings(self, settings: Any,
                 specification: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
        """Every way ``settings`` break the contract, in path order: the kind of each, the
        JSON Schema keyword that broke, and its message prefixed with the path of the value it
        concerns, written the way configuration is read (``(settings)`` for the root).

        ``specification`` is a part of the contract that its declaration has interpreted at a
        setting path; the value is then judged against that part, by this same pass.
        """
        found: list[tuple[str, str]] = []
        for error in sorted(
            Draft202012Validator((self.contract if specification is None else specification)
                                 or {}).iter_errors(settings),
            key=lambda one: [str(part) for part in one.absolute_path],
        ):
            located = ""
            for part in error.absolute_path:
                located += f"[{part}]" if isinstance(part, int) else (
                    f".{part}" if located else str(part))
            found.append((str(error.validator), f"{located or '(settings)'}: {error.message}"))
        return found

    def violations(self, settings: Any,
                   specification: Mapping[str, Any] | None = None) -> list[str]:
        """Every way the settings violate the contract, in path order, one message each;
        empty when they satisfy it."""
        return [message for _kind, message in self.findings(settings, specification)]

    def review(self, settings: Any, specification: Mapping[str, Any] | None = None
               ) -> tuple[list[str], list[str]]:
        """What settings break, split into unsupported keys and real violations.

        An unsupported key is one the definition does not allow at that position (a JSON
        Schema additionalProperties error): the setting is not part of the contract, and
        nothing reads it. Everything else -- a missing required setting, a wrong type, a value
        outside the allowed set, settings matching no variant -- is a violation.

        Returns:
            ``(unsupported, violations)``, each a list of messages in path order.
        """
        found = self.findings(settings, specification)
        return ([message for kind, message in found if kind == "additionalProperties"],
                [message for kind, message in found if kind != "additionalProperties"])


@dataclass(frozen=True)
class ApplicationOperation(ApplicationContract):
    """One operation an application publishes for workflows, with its contract.

    ``contract_definition`` is a JSON Schema (2020-12) of the settings the
    operation reads; ``contract_sample`` is the starter settings a new settings
    instance copies. Both are the application's own published answer, checked
    when the registration is read (:meth:`check`), and the coordinator validates
    every step's settings against the definition (:meth:`review`) before
    dispatch. Neither holds workflow values.
    """

    name: str
    description: str = ""
    contract_definition: Mapping[str, Any] = field(default_factory=dict, hash=False)
    contract_sample: Mapping[str, Any] = field(default_factory=dict, hash=False)

    @property
    def contract(self) -> Any:
        """Its schema: the definition of the settings it reads."""
        return self.contract_definition

    def check(self, label: str) -> None:
        """Refuse a contract whose definition or sample is unusable: the definition as every
        contract is checked, and the sample, which must be an object that satisfies it.

        Raises:
            ConfigError: The definition or the sample is refused.
        """
        super().check(label)
        if not isinstance(self.contract_sample, Mapping):
            raise ConfigError(f"Operation '{label}' publishes no contract_sample object.")
        violations = self.violations(self.contract_sample)
        if violations:
            raise ConfigError(
                f"Operation '{label}' contract_sample does not satisfy its definition: "
                + "; ".join(violations)
            )

    def variant(self, settings: Any) -> Mapping[str, Any] | None:
        """The oneOf variant of its contract that ``settings`` select, or None."""
        return settings_variant(self.contract or {}, settings)

    def applied_contract(self, settings: Any) -> Mapping[str, Any] | None:
        """Its contract with the variant ``settings`` select in place of the choice
        between variants, so each finding names its own setting; None where they
        select none."""
        branch = self.variant(settings)
        if branch is None:
            return None
        rest = {key: value for key, value in self.contract.items() if key != "oneOf"}
        return {**rest, "allOf": [*rest.get("allOf", []), branch]}

    def carried(self, settings: Mapping[str, Any], before: Mapping[str, Any] | None,
                after: Mapping[str, Any]) -> dict[str, Any]:
        """``settings`` as they move from variant ``before`` to variant ``after``.

        A setting the contract declares for every variant stays. One ``after`` declares
        stays unless ``before`` declared it differently. One ``after`` does not declare
        stays only where ``before`` did not either and ``after`` allows others.
        """
        common = self.contract.get("properties", {})
        held = (before or {}).get("properties", {})
        wanted = after.get("properties", {})

        def stays(key: str) -> bool:
            if key in common:
                return True
            if key in wanted:
                return key not in held or held[key] == wanted[key]
            return key not in held and after.get("additionalProperties") is not False

        return {key: value for key, value in settings.items() if stays(key)}

    def specification_at(self, path: list[Any], settings: Any = None) -> dict[str, Any] | None:
        """What its contract declares for the setting at ``path`` (#2522), or None where it
        declares none: a key names a property (or the keyed map the object allows), an index
        names the items of a list. ``settings`` -- the values the contract is read for --
        select the oneOf variant that applies at each step of the way."""
        specification: Mapping[str, Any] = self.contract or {}
        values = settings
        for part in path:
            specification = settings_shape(specification, values)
            extra = specification.get("additionalProperties")
            specification = (
                specification.get("items") if isinstance(part, int)
                else dict(specification.get("properties") or {}).get(
                    part, extra if isinstance(extra, Mapping) else None)) or {}
            values = (values[part] if (
                isinstance(values, list) and isinstance(part, int) and part < len(values))
                or (isinstance(values, Mapping) and not isinstance(part, int)
                    and part in values) else None)
            if not specification:
                return None
        return dict(specification)

    def declared_type(self, path: list[Any], settings: Any = None) -> str | None:
        """The JSON Schema type its contract declares for the setting at ``path``, or None
        where it declares none or describes no such setting."""
        specification = self.specification_at(path, settings)
        return None if specification is None else specification.get("type")

    def constants(self, path: list[Any], settings: Any = None) -> list[Any]:
        """The values its contract names as constants of the setting at ``path``: each const
        of its oneOf entries, in order; none where it declares none."""
        specification = self.specification_at(path, settings) or {}
        return [one["const"] for one in specification.get("oneOf", []) if "const" in one]

    def read(self, path: list[Any], settings: Any, text: str) -> Any:
        """``text`` read as the value its contract declares for the setting at ``path``: the
        boolean literals ``true`` and ``false``, an integer, a number, and JSON for an array or
        an object. A setting of another or no declared type is the text as it stands.

        Raises:
            ValueError: The text is not a value of the declared type.
        """
        kind = self.declared_type(path, settings)
        if kind == "boolean":
            if text not in ("true", "false"):
                raise ValueError(text)
            return text == "true"
        if kind == "integer":
            return int(text)
        if kind == "number":
            return float(text)
        if kind in ("array", "object"):
            return json.loads(text)
        return text


#: How a canonical-object capability is accessed (#1196 D1, #45 step 17).
CAPABILITY_ACCESS = frozenset({"read", "write"})

#: A canonical, behavior-surface capability key: dotted lower-case segments,
#: e.g. ``file.text``. The same shape code.application_capability checks.
_CAPABILITY_KEY = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


@dataclass(frozen=True)
class ApplicationCapability(ApplicationContract):
    """One canonical-object capability an application publishes (#1196 D1).

    Behavior of the canonical object the application hosts, by its canonical
    key (``file.text``), the identity kinds it applies to, an input contract
    (JSON Schema 2020-12, no sample) and whether it reads or writes. A
    declaration only: what implements it is the owner's own catalogue, and
    nothing here names, imports or resolves it.
    """

    key: str
    description: str
    target_kinds: tuple[str, ...]
    input_contract: Mapping[str, Any] = field(default_factory=dict, hash=False)
    access: str = "read"

    @property
    def contract(self) -> Any:
        """Its schema: the contract of the inputs it takes."""
        return self.input_contract


@dataclass(frozen=True)
class Application:
    """One configured application.

    Identity and the settings execution needs -- ``app_path``, ``entry_point``
    and whether the shared parameters are passed -- beside the commands it
    exposes. One object, so a consumer that has an application does not go back
    to the registry for the half it is missing.
    """

    name: str
    label: str = ""
    app_type: str = "python"
    app_path: str = ""
    entry_point: str = "main.py"
    shared_parameters: bool = False
    #: How much this application records, when it overrides the installation.
    #:
    #: Installation-owned: how loud an application runs is an operational
    #: decision about this installation, not something the distribution
    #: publishes about itself.
    #:
    #: EMPTY MEANS INHERIT, and is left empty rather than defaulted here. The
    #: precedence chain is resolved once, at settlement, and it can only
    #: distinguish "this application asked for a level" from "this application
    #: said nothing" while absence is still absence. Normalizing it to a level
    #: here would silently make every application an override and leave the
    #: installation term with nothing to answer.
    log_level: str = ""
    #: The icon this application is known by, as a name in the shared library.
    #:
    #: Published by the distribution, beside its CLI and its operations, because
    #: which mark is an application's own is a fact about the application. The
    #: surface drawing it holds the artwork and nothing else; a NAME crosses,
    #: never markup -- an installed distribution is not a source the Console's
    #: raw-SVG path accepts.
    #:
    #: OPTIONAL HERE, REQUIRED BY POLICY OF THE ESTATE'S OWN PACKAGES. The two
    #: are different contracts on purpose: an external application has no
    #: package to publish one and a declaration predating this field is still
    #: valid, so both stay legal and are drawn with the generic application
    #: mark. That the estate's own registrations must each publish one is
    #: enforced by a test, not by this default -- reading the empty string as
    #: laxity is the misreading this comment exists to prevent.
    icon: str = ""
    #: The panel kind this application is drawn by, published by the
    #: distribution beside its icon. Empty means the general application panel.
    panel: str = ""
    #: The tree node type this application's node is, published by the
    #: distribution beside its icon and panel (backlog 1098): which governed
    #: node actions its node offers. Empty means the ordinary application node.
    node_type: str = ""
    #: The application's own parameters, declared under ``cli.parameters``.
    #:
    #: Not every application has commands. Several declare parameters at this
    #: level and no subcommand at all, and ``build_app_command`` invokes those
    #: with flags and no command word. So both levels are carried: an
    #: application that takes arguments without naming a command is an ordinary
    #: shape, not a declaration missing its commands.
    parameters: tuple[ApplicationCommandParameter, ...] = field(default=())
    #: Groups over :attr:`parameters`, declared under ``cli.parameter_groups``.
    parameter_groups: tuple[ApplicationParameterGroup, ...] = field(default=())
    commands: tuple[ApplicationCommand, ...] = field(default=())
    #: The operations this application allows a workflow to invoke.
    #:
    #: The published half of the workflow contract: a declared process names one
    #: of these, and its step settings are validated against the operation's
    #: contract_definition (JSON Schema) before anything is dispatched. Not the
    #: CLI parameter vocabulary: an operation's settings are hierarchical, so
    #: the contract is a schema rather than a parameter list (backlog 939).
    #:
    #: Empty until an application publishes them. Which operations an
    #: application approves is its own answer, and an empty tuple means it has
    #: not given one -- never that it approves everything.
    workflow_operations: tuple[ApplicationOperation, ...] = field(default=())
    #: The implementations this application approves for its workflow
    #: operations, operation name -> callable (backlog 963).
    #:
    #: The other half of binding: a workflow step binds to one of
    #: :attr:`workflow_operations` and to the implementation published here.
    #: Taken from the registration's ``approved_implementations`` as the
    #: finished mapping the application itself built; nothing here imports an
    #: application module. Empty until an application publishes it.
    approved_implementations: Mapping[str, Callable[..., Any]] = field(
        default_factory=dict, hash=False,
    )
    #: The canonical-object capabilities this application publishes (#1196 D1).
    #:
    #: Beside, not inside, :attr:`workflow_operations`: behavior of the object
    #: the application hosts, not a workflow step. Empty until published, and
    #: empty never means everything.
    capabilities: tuple[ApplicationCapability, ...] = field(default=())
    #: The application's AI definition, part of its installation settings (#1296).
    #:
    #: As the installation row carries it (control.application_installation_vw.ai:
    #: is_enabled, the stated defaults, the engines, tools and tasks available to
    #: this application), opaque here: the application that consumes it owns its
    #: meaning, as it owns every other setting sent to it. Empty when the
    #: application defines none.
    ai: Mapping[str, Any] = field(default_factory=dict, hash=False)
    #: Installation-scoped configuration owned by this application, not ctx.
    settings: Mapping[str, Any] = field(default_factory=dict, hash=False)
    #: The installation's path context this application's own IO goes through
    #: (backlog 3256): the very PathResolver it was built with, which owns the
    #: permitted roots. None where it was built without one, and then every IO
    #: capability refuses.
    paths: PathResolver | None = field(
        default=None, repr=False, compare=False, hash=False,
    )

    #: The presentation an application's settings require (#1150): what the
    #: Console's registry presents it with. Not :attr:`panel`, the retired
    #: application -> panel mapping, which only the Loader openings still read
    #: until #1151.
    PANEL_TYPE: ClassVar[str] = "application"

    #: Transient settings belong to an independently opened Application, never to
    #: its shared registration or the browser. Not configuration persistence.
    _run_settings: dict[str, Any] = field(default_factory=dict, init=False,
                                         repr=False, compare=False, hash=False)
    _maps: dict[str, Any] = field(default_factory=dict, init=False,
                                  repr=False, compare=False, hash=False)
    #: The Execution this independently opened Application requested (#2027): the
    #: launched operation. It owns its identity, state, exit and output; this holds
    #: only that one reference (the Application is frozen, so the holder is a list),
    #: empty before any run.
    _run: list[Any] = field(default_factory=list, init=False,
                            repr=False, compare=False, hash=False)
    #: Admission of a run: held from the check that none is running until the Execution
    #: it launched is retained, so overlapping requests cannot each be admitted.
    _admission: Any = field(default_factory=threading.Lock, init=False,
                            repr=False, compare=False, hash=False)

    def workflow_operation(self, name: str) -> ApplicationOperation | None:
        """The workflow operation it publishes under ``name``, by identity (#2228); None
        where it publishes none."""
        return next((one for one in self.workflow_operations if one.name == name), None)

    def approved_implementation(self, name: str) -> Callable[..., Any] | None:
        """The implementation it approves for its workflow operation ``name`` (#2228);
        None where it approves none -- never resolved by importing a name."""
        return self.approved_implementations.get(name)

    @staticmethod
    def external_implementation(
        ctx: Any, run_log: Any, settings: Mapping[str, Any], run: Any, step: Any,
    ) -> "StepResult":
        """The approved implementation of an external Application's workflow operation.

        Called by the Step's own Run (:meth:`StepExecution.execute`) with the step it
        executes. The Step's Application is asked to launch the operation the Step is
        bound to, through the existing launch, as a child of that Run. The launched
        Run settles from the process's own end (``LaunchedApp.process_finished``); its
        outcome is the Step's: ``ok`` when it SUCCEEDED, ``failed`` with its recorded
        error otherwise. The launch is released before the result is returned.

        Args:
            ctx: The runtime holding the installation's Applications and its Control.
            run_log: The Step's run log; the launched process's output is kept in it as an
                APP_EXECUTION record naming the launched Run.
            settings: The Step's settings, which are the operation's inputs.
            run: The Step's Run, the parent of the launched Run.
            step: The Step executed; its Application and operation are launched.

        Returns:
            The Step's result, named for the Step.
        """
        from rey_lib.logs.execution_records import log_app_execution  # noqa: PLC0415
        from rey_lib.run.app_channel import LaunchedApp  # noqa: PLC0415 -- the existing launch
        from rey_lib.workflow.engine import StepResult  # noqa: PLC0415 -- the Step's result

        launched = LaunchedApp.launch_operation(
            ctx, step.application.name, step.operation.name, settings, parent=run)
        logged = 0
        keeping = threading.Lock()

        def keep(_changed: Any) -> None:
            """Write what the launched Run has written since it was last written, now.

            An INFO record at the Step's place names the launched Run, so output written
            before a crash is in the run log whatever happens to the process after it.
            The observer is told on the writing threads, so what is read and what is
            written is one step: no output is written twice or out of order.
            """
            nonlocal logged
            with keeping:
                written = launched.projection()["stdout"]
                if len(written) > logged:
                    run_log.append("INFO", run=run, message=written[logged:],
                                   launched_run_id=launched.run_id)
                    logged = len(written)

        # The output the launched Run holds and delivers live is written as it arrives:
        # the Run tells this observer on each write. Its output reader may have written
        # before this attached, so what it already holds is kept at once.
        launched.observe(keep)
        keep(launched)
        try:
            launched.wait()
        finally:
            launched.close()
            keep(launched)
            # The outcome is a fact of the settled Run, so the output is kept once more,
            # whole, as the one APP_EXECUTION record with the status and exit code the
            # Run ended with, not the RUNNING it was when the output arrived.
            written = launched.projection()["stdout"]
            if written:
                log_app_execution(
                    run_log, run=run, app=step.application.name, status=launched.status,
                    exit_code=launched.exit_code, stdout_summary=written,
                    launched_run_id=launched.run_id)
        if launched.status == launched.SUCCEEDED:
            return StepResult(name=step.id, status="ok")
        return StepResult(name=step.id, status="failed", detail=launched.error or "")

    @staticmethod
    def create_folder_implementation(
        ctx: Any, run_log: Any, settings: Mapping[str, Any], run: Any, step: Any,
    ) -> "StepResult":
        """Create the folder a step names, through the step's own Application.

        A dry run (``run.apply`` False) checks the path against the permitted roots and
        creates nothing, whether or not the step is marked ``apply_only``.

        Args:
            ctx: The runtime of the Step's Run.
            run_log: The Step's run log.
            settings: The Step's settings; ``path`` is the folder.
            run: The Step's Run, which states whether this direction applies.
            step: The Step executed; its Application creates the folder.

        Returns:
            The Step's result.

        Raises:
            ConfigError: ``path`` is blank or outside the permitted roots.
        """
        from rey_lib.workflow.engine import StepResult  # noqa: PLC0415 -- the Step's result

        path = str(settings.get("path") or "")
        if not path.strip():
            # A blank path would resolve to the root and succeed without doing anything.
            _log.debug(_REFUSED, step.application.name, "missing_path", path)
            raise ConfigError("create_folder needs 'path'.")
        if not run.apply:
            step.application._location(path)
            return StepResult("create_folder", "ok", f"Would create {path}")
        step.application.create_folder(path)
        return StepResult("create_folder", "ok", path)

    def application_map(self, ctx: Any) -> Any:
        """This live Application's retained, independently navigable input map."""
        if "flow" not in self._maps:
            from rey_lib.inferred_architecture.object_map import ObjectMap
            from rey_lib.config.bootstrap import open_shared_control
            control = open_shared_control(ctx).shared_control
            self._maps["flow"] = ObjectMap.for_application(self.name, control)
        return self._maps["flow"]

    def map_action(self, ctx: Any, action: str = "open", **given: Any) -> Any:
        """Navigate this Application's retained map; return a source selection if requested."""
        mapped = self.application_map(ctx)
        if action == "focus":
            mapped.focus(**dict(given.get("focus") or {}))
        elif action == "click":
            mapped.click(given.get("node"))
        elif action == "double_click":
            # A drill that leaves the map -- a symbol into its code-object map (#1638) --
            # answers the subject it opens, as a right-click does.
            return mapped.double_click(str(given.get("node") or ""))
        elif action == "context_click":
            return mapped.context_click(str(given.get("node") or ""))
        elif action == "explain":
            # The drawn object itself (#1925): the map's one explanation selection.
            return mapped.explain(str(given.get("node") or ""))
        elif action == "edit_layout":
            mapped.edit_layout(given.get("geometry"), given.get("scope"))
        elif action == "save":
            mapped.save(given.get("scope"))
        elif action != "open":
            raise ConfigError(f"Application map answers no action {action!r}.")
        return None

    def subject_reference(self) -> dict[str, Any]:
        """This Application as a subject (#1955, #2182): its configured name, the
        ``application_id`` it is configured and opened by."""
        return {"kind": "application", "application_id": self.name}

    def for_console(self, ctx: Any) -> "Application":
        """An independent live Application for one Console opening (#1255)."""
        opened = replace(self)
        if not opened.commands:
            # Application-level CLI parameters describe the root invocation,
            # not a missing command and never an invented subcommand word.
            object.__setattr__(opened, "commands", (ApplicationCommand(
                name="", parameters=opened.parameters,
                parameter_groups=opened.parameter_groups),))
        opened.refresh_choices(ctx)
        offered = [one for one in opened.commands if one.invocation == INVOCATION_RUN]
        opened._run_settings.update(command=offered[0].name if offered else "",
                                    values={}, modes={})
        return opened

    def refresh_choices(self, ctx: Any) -> None:
        """Refresh declared choice sources through their existing configuration owners.

        The declaration is retained by the Application, not sent to the panel to
        resolve. This updates this opening only; it never writes configuration.
        """
        def refreshed(parameter: ApplicationCommandParameter) -> ApplicationCommandParameter:
            if not parameter._choice_source:
                return parameter
            return replace(parameter, possible_values=_choices({
                "name": parameter.name,
                "possible_values_from": parameter._choice_source,
            }, ctx, self.name))

        object.__setattr__(self, "commands", tuple(
            replace(command, parameters=tuple(refreshed(one) for one in command.parameters))
            for command in self.commands))

    def update_settings(self, changes: Mapping[str, Any]) -> None:
        """Accept command, mode and parameter edits into this live Application.

        Values are retained per command and per mode. Only the active parameters
        enter a run request. Incomplete drafts are valid settings; Run validates
        completeness, while unknown commands/fields/modes are refused here.
        """
        if not self._run_settings:
            raise ConfigError("Application run settings require a live Console opening.")
        if not isinstance(changes, Mapping):
            raise ConfigError("Application settings changes must be a mapping.")
        for section in ("modes", "values"):
            if section in changes and not isinstance(changes[section], Mapping):
                raise ConfigError(f"Application settings {section} must be a mapping.")
        unknown = set(changes) - {"command", "modes", "values"}
        if unknown:
            raise ConfigError(f"Unknown Application settings: {', '.join(sorted(unknown))}.")
        selected = str(changes.get("command", self._run_settings["command"]))
        command = self.command(selected)
        if command is None or command.invocation != INVOCATION_RUN:
            raise ConfigError(f"Application '{self.name}' offers no runnable command '{selected}'.")
        modes = self._settings_modes(command)
        supplied_modes = dict(changes.get("modes") or {})
        groups = {one.name: one for one in command.mode_groups}
        for name, mode in supplied_modes.items():
            if name not in groups or mode not in {one.name for one in groups[name].modes}:
                raise ConfigError(f"Command '{selected}' offers no mode '{name}: {mode}'.")
        modes.update(supplied_modes)
        values = dict(self._run_settings["values"].get(selected, {}))
        parameters = {one.name: one for one in command.parameters}
        for name, value in dict(changes.get("values") or {}).items():
            parameter = parameters.get(name)
            if parameter is None:
                raise ConfigError(f"Command '{selected}' publishes no parameter '{name}'.")
            if parameter.value_type == "flag":
                if not isinstance(value, bool) and value not in ("true", "false", ""):
                    raise ConfigError(f"Parameter '{name}' takes a boolean value.")
                value = value is True or value == "true"
            try:
                values[name] = json.loads(json.dumps(value, allow_nan=False))
            except (ValueError, TypeError) as exc:
                raise ConfigError(f"Parameter '{name}' must be a transportable value.") from exc
        self._run_settings["command"] = selected
        self._run_settings["values"][selected] = values
        self._run_settings["modes"][selected] = modes

    def _settings_modes(self, command: ApplicationCommand) -> dict[str, str]:
        defaults = {group.name: group.default or (group.modes[0].name if group.modes else "")
                    for group in command.mode_groups}
        return {**defaults, **self._run_settings.get("modes", {}).get(command.name, {})}

    def _settings_parameters(self, command: ApplicationCommand) -> tuple[ApplicationCommandParameter, ...]:
        modes = self._settings_modes(command)
        return tuple(replace(parameter, required=parameter.required or bool(
            parameter.required_when and all(modes.get(group) in names
                                            for group, names in parameter.required_when)),
                             mode_membership=(), required_when=())
                     for parameter in command.parameters
                     if all(modes.get(group) in names
                            for group, names in parameter.mode_membership))

    def prepare_run(self) -> dict[str, Any]:
        """The validated command and values the existing run owner may execute.

        This does not launch, persist, build another argv or own a Run lifecycle.
        Parameter validation and argument construction use the command's existing
        public contract; a caller cannot select another Application through it.
        """
        command = self.command(str(self._run_settings.get("command") or ""))
        if command is None or command.invocation != INVOCATION_RUN:
            raise ConfigError("No runnable Application command is selected.")
        active = self._settings_parameters(command)
        values = self._run_settings["values"].get(command.name, {})
        params: dict[str, Any] = {}
        for parameter in active:
            value = values.get(parameter.name)
            present = value is not None and not (isinstance(value, str) and not value.strip())
            if parameter.required and not present:
                raise ConfigError(f"Command '{command.name}' requires '{parameter.name}'.")
            if not present:
                continue
            if parameter.value_type == "choice" and str(value) not in parameter.possible_values:
                raise ConfigError(f"Parameter '{parameter.name}' offers no choice '{value}'.")
            if parameter.value_type == JSON_VALUE_TYPE and isinstance(value, str):
                try:
                    value = json.loads(value)
                except (ValueError, TypeError) as exc:
                    raise ConfigError(f"Parameter '{parameter.name}' takes JSON.") from exc
            if parameter.value_type in ("integer", "float"):
                try:
                    value = int(value) if parameter.value_type == "integer" else float(value)
                except (ValueError, TypeError) as exc:
                    raise ConfigError(f"Parameter '{parameter.name}' takes {parameter.value_type}.") from exc
            params[parameter.name.replace("-", "_")] = value
        try:
            json.dumps(params, allow_nan=False)
        except (ValueError, TypeError) as exc:
            raise ConfigError("Application run settings contain an invalid numeric or structured value.") from exc
        replace(command, parameters=active).arguments(params)
        return json.loads(json.dumps({"command": command.name, "params": params}, allow_nan=False))

    def run(self, ctx: Any, changed: Callable[[], None]) -> dict[str, Any]:
        """Start the command this Application is set to, and hold its run (#2027).

        The Application owns its execution: the command and values ``prepare_run``
        validates are requested as this application's published operation through the
        existing launch (``LaunchedApp.launch_operation`` in ``ctx``, carrying the
        signed-in user's credential), which answers the Execution that owns the run:
        its identity, state, exit and output. Only that reference is held here;
        ``run_projection`` reads what the Execution publishes, and ``changed`` is
        called by the Execution's own observation on each write and its settlement,
        so the owner pushes it. One run at a time: the next is refused while the held
        Execution has not settled, and replaces it, releasing its launch, once it has.

        Returns:
            The run as projected once the application has attached or been refused.

        Raises:
            ConfigError: When this Application's run is still in progress, and as
                ``prepare_run`` and the launch refuse.
        """
        from rey_lib.run.app_channel import LaunchedApp  # noqa: PLC0415 -- the existing launch

        with self._admission:
            held = self._run[0] if self._run else None
            if held is not None and held.status not in held.TERMINAL:
                raise ConfigError(f"Application '{self.name}' is still running its command.")
            prepared = self.prepare_run()
            launched = LaunchedApp.launch_operation(ctx, self.name, prepared["command"],
                                                    prepared["params"])
            self._run[:] = [launched]
            launched.observe(lambda _changed: changed())
            if held is not None:
                held.close()
        launched.connected()
        return self.run_projection()

    def release(self) -> None:
        """This Application is no longer held: ask the Execution it retains to release.

        The release is the Execution's own (``close``), asked of it whether it is running or
        has settled; nothing is waited for, stopped or collected here, and the Application
        settles nothing. Nothing is retained before a run, and then nothing is asked.
        """
        with self._admission:
            held = self._run[0] if self._run else None
        if held is not None:
            held.close()

    def run_projection(self) -> dict[str, Any]:
        """The run this Application requested, as its Execution publishes it (#2027).

        Its Application Run id, the command, whether it is still running and its exit
        code once ended (None where none was observed), and its output: ``stdout`` is
        all of it and ``stdout_cursor`` its length -- the shape a run's projection
        carries, so a reader appends only what it has not shown. Nothing is held here
        but the Execution. Empty before any run.
        """
        if not self._run:
            return {}
        (execution,) = self._run
        shown = execution.projection()
        return {"run_id": shown["run_id"], "command": shown["subject_name"],
                "running": shown["status"] not in execution.TERMINAL,
                "exit_code": execution.exit_code,
                "stdout": shown["stdout"], "stdout_cursor": shown["stdout_cursor"],
                "children": shown["children"]}

    def settings_projection(self) -> dict[str, Any]:
        """Current settings and applicability, decided here rather than by a panel."""
        command = self.command(str(self._run_settings.get("command") or ""))
        if command is None:
            return {"command": "", "values": {}, "modes": {}, "parameters": [],
                    "can_run": False, "error": "No runnable command is available."}
        try:
            self.prepare_run()
            error = ""
        except ConfigError as refused:
            error = str(refused)
        return {
            "command": command.name,
            "values": json.loads(json.dumps(self._run_settings["values"].get(command.name, {}))),
            "modes": self._settings_modes(command),
            "parameters": [{"name": one.name, "required": one.required}
                           for one in self._settings_parameters(command)],
            "can_run": not error,
            "error": error,
        }

    def command(self, name: str) -> ApplicationCommand | None:
        """The command of that name, or None where this application has none."""
        return next((one for one in self.commands if one.name == name), None)

    def projection(self) -> dict[str, Any]:
        """This application's settings, as they are presented (#1150).

        Its identity and the commands a run can start -- each with its exclusive
        choices and the parameters it takes -- read from what construction
        already settled; nothing is re-read or normalized here. A hosted
        command is not offered: it needs the launcher's channel (#1166). Which
        marks stand for an alternative, which parameters belong to which modes,
        and which of a load's objects a parameter configures are carried as
        declared, never interpreted.
        """
        return {
            "panel_type": self.PANEL_TYPE,
            "application_id": self.name,
            **({"map": self._maps["flow"].projection()} if "flow" in self._maps else {}),
            **({"settings": self.settings_projection()} if self._run_settings else {}),
            # The run this Application started (#2027), as it holds it.
            **({"run": self.run_projection()} if self._run else {}),
            "label": self.label,
            # The AI this installation gives the application, as carried (#1296).
            "ai": json.loads(json.dumps(dict(self.ai))),
            "commands": [
                {
                    "name": command.name,
                    "label": command.name or self.label or self.name,
                    "description": command.description,
                    "mode_groups": [
                        {
                            "name": group.name,
                            "label": group.label,
                            "default": group.default,
                            "modes": [
                                {"name": mode.name, "label": mode.label, "icons": list(mode.icons)}
                                for mode in group.modes
                            ],
                        }
                        for group in command.mode_groups
                    ],
                    "parameters": [
                        {
                            "name": parameter.name,
                            "value_type": parameter.value_type,
                            "required": parameter.required,
                            "description": parameter.description,
                            "possible_values": list(parameter.possible_values),
                            "mode_membership": {
                                group: list(modes) for group, modes in parameter.mode_membership
                            },
                            "required_when": {
                                group: list(modes) for group, modes in parameter.required_when
                            },
                            "placeholder": parameter.placeholder,
                            "placement": parameter.placement,
                            "load_object": parameter.load_object,
                        }
                        for parameter in command.parameters
                    ],
                }
                for command in self.commands if command.invocation == INVOCATION_RUN
            ],
        }

    def command_line(
        self, ctx: Any, operation: str, inputs: Mapping[str, Any],
    ) -> list[str]:
        """The executable invocation of one published operation, from this configuration.

        The configured Python and this application's entry point; the
        installation's configuration when it takes the shared parameters; then
        the operation and its arguments, converted from ``inputs`` by the
        operation itself (:meth:`ApplicationCommand.arguments`). An external
        application's entry point, as the catalogue registers it, is its
        executable; it is followed by its own application-level parameter values
        (:meth:`_application_arguments`) and then the same arguments, with no
        interpreter and no subcommand. An executable the host cannot start is the
        launched process's failure, which its Run records.

        Raises:
            ConfigError: When this application publishes no such operation, the
                runtime names no Python executable, a shared-parameter
                application has no configuration path, or an external application's
                parameter values or step inputs are refused
                (:meth:`_application_arguments`).
        """
        command = self.command(operation)
        if command is None:
            raise ConfigError(
                f"application '{self.name}' publishes no operation '{operation}'."
            )
        if self.app_type != "python":
            return ([self.entry_point] + self._application_arguments(inputs)
                    + command.arguments(inputs))
        runtime = getattr(ctx, "runtime", None)
        python = getattr(getattr(runtime, "python", None), "executable", None)
        if not python:
            raise ConfigError("ctx.runtime.python.executable is required.")
        line = [str(Path(str(python)).expanduser()),
                str(Path(self.app_path).expanduser() / self.entry_point)]
        if self.shared_parameters:
            config_path = getattr(ctx, "config_path", None)
            if not config_path:
                raise ConfigError("config_path is required.")
            line += ["--config-path", str(Path(str(config_path)).expanduser())]
        return line + ([command.name] if command.name else []) + command.arguments(inputs)

    def _application_arguments(self, inputs: Mapping[str, Any]) -> list[str]:
        """The command-line form of this application's own parameter values.

        The values are the installation's, under ``parameters`` in :attr:`settings`
        (parameter name -> value); each names a parameter this application declares at
        its own level (:attr:`parameters`). They render in DECLARATION order, by the
        rule every parameter shares (:meth:`ApplicationCommandParameter.arguments`),
        whatever order the installation wrote them in. Nothing is written back: the
        values stay in the settings, and the launch records the step's inputs only.

        A step supplies only its own command's inputs: one naming an
        application-level parameter is refused, whether or not the installation gave
        that parameter a value, so a parameter has one level that supplies it.

        Args:
            inputs: The step's semantic inputs.

        Raises:
            ConfigError: When the installation's values are not a mapping, name a
                parameter this application does not declare at its own level, or a
                step input names an application-level parameter, or a required
                application-level parameter has no value.
        """
        values = self.settings.get("parameters", {})
        if not isinstance(values, Mapping):
            raise ConfigError(
                f"application '{self.name}' settings 'parameters' must map each "
                "application-level parameter to its value."
            )
        by_value = {one.name.replace("-", "_"): one for one in self.parameters}
        given = {str(name).replace("-", "_"): value for name, value in values.items()}
        undeclared = sorted(set(given) - set(by_value))
        if undeclared:
            raise ConfigError(
                f"application '{self.name}' declares no application-level parameter for "
                f"{', '.join(undeclared)}."
            )
        supplied = sorted(set(inputs) & set(by_value))
        if supplied:
            raise ConfigError(
                f"application '{self.name}' takes {', '.join(supplied)} at application "
                "level; a step does not supply it."
            )
        arguments: list[str] = []
        for key, parameter in by_value.items():
            arguments += parameter.arguments(given.get(key), f"application '{self.name}'")
        return arguments

    @property
    def command_names(self) -> tuple[str, ...]:
        """Every command name this application offers.

        The names of :attr:`commands`, and nothing else. Construction has
        already normalized the two declaration styles into one, so this is a
        reading of the commands rather than a second rule about where they come
        from.
        """
        return tuple(one.name for one in self.commands)

    # -- Common IO (backlog 3256) ---------------------------------------------
    #
    # Plain files and folders beneath the installation's permitted roots. Files
    # in the governed manifest stay with their existing owners. A path check and
    # the action after it are two steps: another process that swaps a link
    # between them is not guarded against.

    def _location(self, path: Any) -> Path:
        """Where ``path`` leads, links followed, authorized by the path context.

        Raises:
            ConfigError: when this application holds no path context, or the
                location is outside the permitted roots.
        """
        if self.paths is None:
            _log.debug(_REFUSED, self.name, "no_path_context", path)
            raise ConfigError(f"application '{self.name}' holds no path context.")
        try:
            location = self.paths.authorize(path)
            # And within what whoever this process works for may reach (#3283).
            Requester.current().require(location, "application_io")
            return location
        except ConfigError:
            _log.debug(_REFUSED, self.name, "not_authorized", path)
            raise

    def _entry(self, path: Any) -> Path:
        """The entry ``path`` names, a link left unfollowed, its folder authorized.

        Raises:
            ConfigError: as :meth:`_location`, for the folder holding the name.
        """
        named = Path(str(path)).expanduser()
        if named.name in ("", ".."):
            return self._location(named)
        return self._location(named.parent) / named.name

    def exists(self, path: Any) -> bool:
        """Whether anything is at ``path``."""
        return self._location(path).exists()

    def is_file(self, path: Any) -> bool:
        """Whether ``path`` is a file."""
        return self._location(path).is_file()

    def is_folder(self, path: Any) -> bool:
        """Whether ``path`` is a folder."""
        return self._location(path).is_dir()

    def read_text(self, path: Any, encoding: str = "utf-8") -> str:
        """The text of the file at ``path``."""
        from rey_lib.files.file_utils import read_text_file  # noqa: PLC0415 -- import cycle

        return read_text_file(self._location(path), encoding=encoding)

    def read_bytes(self, path: Any) -> bytes:
        """The bytes of the file at ``path``."""
        from rey_lib.files.file_utils import read_bytes_file  # noqa: PLC0415 -- import cycle

        return read_bytes_file(self._location(path))

    def write_text(self, path: Any, text: str, encoding: str = "utf-8") -> Path:
        """Write ``text`` to ``path``, replacing any existing file."""
        from rey_lib.files import primitive_file_io  # noqa: PLC0415 -- import cycle

        _log.debug(_ATTEMPTING, self.name, "write_text", path)
        return primitive_file_io.write_text(self._location(path), text, encoding=encoding)

    def write_bytes(self, path: Any, data: bytes) -> Path:
        """Write ``data`` to ``path``, replacing any existing file."""
        from rey_lib.files import primitive_file_io  # noqa: PLC0415 -- import cycle

        _log.debug(_ATTEMPTING, self.name, "write_bytes", path)
        return primitive_file_io.write_bytes(self._location(path), data)

    def append_text(self, path: Any, text: str, encoding: str = "utf-8") -> Path:
        """Append ``text`` to the file at ``path``, creating it when missing."""
        from rey_lib.files import primitive_file_io  # noqa: PLC0415 -- import cycle

        _log.debug(_ATTEMPTING, self.name, "append_text", path)
        return primitive_file_io.append_text(self._location(path), text, encoding=encoding)

    def copy_file(self, source: Any, target: Any) -> Path:
        """Copy the file at ``source`` to ``target``, replacing any existing file."""
        from rey_lib.files.file_utils import copy_file  # noqa: PLC0415 -- import cycle

        _log.debug(_ATTEMPTING_PAIR, self.name, "copy_file", source, target)
        origin = self._location(source)
        destination = self._location(target)
        return copy_file(origin, destination.parent, destination.name)

    def move_file(self, source: Any, target: Any) -> Path:
        """Move the file or link at ``source`` to ``target``, replacing any existing file.

        A link is moved itself, not what it leads to. It does not move between
        file systems.

        Raises:
            IsADirectoryError: when ``source`` is a folder.
            FileNotFoundError: when nothing is there, or ``source`` is a broken link.
            ConfigError: when a path is refused, or ``source`` is a link and
                ``target`` is what it leads to, which the move would destroy.
        """
        from rey_lib.files.file_utils import move_file  # noqa: PLC0415 -- import cycle

        _log.debug(_ATTEMPTING_PAIR, self.name, "move_file", source, target)
        origin = self._entry(source)
        destination = self._location(target)
        if origin.is_dir() and not origin.is_symlink():
            _log.debug(_REFUSED, self.name, "source_is_folder", origin)
            raise IsADirectoryError(f"Path is not a file: {origin}")
        if origin.is_symlink() and destination.exists() and origin.exists() \
                and origin.samefile(destination):
            _log.debug(_REFUSED, self.name, "target_is_what_link_leads_to", destination)
            raise ConfigError(f"Cannot move a link onto what it leads to: {destination}")
        return move_file(origin, destination.parent, destination.name)

    def delete_file(self, path: Any) -> bool:
        """Delete the file or link at ``path``; False when nothing is there.

        A link is removed itself, whatever it leads to; its target is untouched.

        Raises:
            ConfigError: when the path is refused.
            FileRoutingError: when ``path`` is a folder.
        """
        from rey_lib.files.file_utils import delete_file  # noqa: PLC0415 -- import cycle
        from rey_lib.logs import record_file_operation  # noqa: PLC0415

        _log.debug(_ATTEMPTING, self.name, "delete_file", path)
        entry = self._entry(path)
        if not entry.is_symlink():
            return delete_file(entry)
        entry.unlink()
        record_file_operation("delete", source_path=str(entry))
        return True

    def create_folder(self, path: Any) -> Path:
        """Create the folder at ``path`` and its missing parents; keep an existing one.

        Raises:
            OSError: when a file is in the way.
        """
        _log.debug(_ATTEMPTING, self.name, "create_folder", path)
        folder = self._location(path)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def list_folder(self, path: Any) -> list[Path]:
        """The entries one level beneath ``path``, hidden ones left out.

        Empty when ``path`` is not a folder.
        """
        from rey_lib.files.file_utils import visible_children  # noqa: PLC0415 -- import cycle

        return visible_children(self._location(path))

    def copy_folder(self, source: Any, target: Any) -> Path:
        """Copy the folder at ``source`` to ``target``, which must not exist.

        Links inside the folder are copied as links, so what they lead to is
        never copied.

        Raises:
            FileExistsError: when anything, a link included, is at ``target``.
            ConfigError: when a path is refused, or ``target`` is inside ``source``.
        """
        _log.debug(_ATTEMPTING_PAIR, self.name, "copy_folder", source, target)
        origin = self._location(source)
        destination = self._location(target)
        if destination.exists() or self._entry(target).is_symlink():
            _log.debug(_REFUSED, self.name, "target_exists", destination)
            raise FileExistsError(f"Target already exists: {destination}")
        if any(one.exists() and one.samefile(origin) for one in destination.parents):
            _log.debug(_REFUSED, self.name, "target_inside_source", destination)
            raise ConfigError(f"Target is inside the source folder: {destination}")
        return Path(shutil.copytree(origin, destination, symlinks=True))

    def move_folder(self, source: Any, target: Any) -> Path:
        """Move the folder at ``source`` to ``target``, which must not exist.

        Links inside the folder stay links.

        Raises:
            NotADirectoryError: when ``source`` is not a folder.
            FileExistsError: when anything, a link included, is at ``target``.
            ConfigError: when a path is refused, ``source`` is a link or is or
                contains a permitted root, or ``target`` is inside ``source``.
        """
        _log.debug(_ATTEMPTING_PAIR, self.name, "move_folder", source, target)
        origin = self._entry(source)
        destination = self._location(target)
        if origin.is_symlink():
            _log.debug(_REFUSED, self.name, "is_link", origin)
            raise ConfigError(f"Cannot move a folder through what is a link: {origin}")
        if not origin.is_dir():
            _log.debug(_REFUSED, self.name, "source_is_not_folder", origin)
            raise NotADirectoryError(f"Path is not a folder: {origin}")
        if any(one.exists() and one.samefile(origin)
               for root in self.paths.allowed_roots() for one in (root, *root.parents)):
            _log.debug(_REFUSED, self.name, "holds_permitted_root", origin)
            raise ConfigError(f"Folder is or contains a permitted root: {origin}")
        if destination.exists() or self._entry(target).is_symlink():
            _log.debug(_REFUSED, self.name, "target_exists", destination)
            raise FileExistsError(f"Target already exists: {destination}")
        if any(one.exists() and one.samefile(origin) for one in destination.parents):
            _log.debug(_REFUSED, self.name, "target_inside_source", destination)
            raise ConfigError(f"Target is inside the source folder: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        return Path(shutil.move(origin, destination))

    def delete_folder(self, path: Any, recursive: bool = False) -> bool:
        """Delete the folder at ``path``; False when nothing is there.

        An empty folder only, unless ``recursive``. ``recursive=True`` destroys
        everything beneath the folder, without recovery and without updating the
        governed manifest. Links inside are removed, never what they lead to.

        Raises:
            ConfigError: when the path is refused, is a link, or is or contains a
                permitted root.
            OSError: when the folder has content and ``recursive`` is False, or
                ``path`` is not a folder.
        """
        _log.debug(_ATTEMPTING, self.name, "delete_folder", path)
        folder = self._entry(path)
        if folder.is_symlink():
            _log.debug(_REFUSED, self.name, "is_link", folder)
            raise ConfigError(f"Cannot delete a folder through what is a link: {folder}")
        if not folder.exists():
            return False
        if any(one.exists() and one.samefile(folder)
               for root in self.paths.allowed_roots() for one in (root, *root.parents)):
            _log.debug(_REFUSED, self.name, "holds_permitted_root", folder)
            raise ConfigError(f"Folder is or contains a permitted root: {folder}")
        if recursive:
            shutil.rmtree(folder)
        else:
            folder.rmdir()
        return True


def hosted_command(ctx: Any, kind: str) -> tuple[Application, ApplicationCommand]:
    """The configured application and hosted command an opening of ``kind`` reaches (#1218).

    Read off ``ctx.applications``: the one hosted command whose
    ``hosted_subject_kinds`` names the kind, as its application published it. The
    kind binds the opening to its host only (#1141).

    Raises:
        ConfigError: When no configured command hosts the kind, or more than one
            claims it.
    """
    found = [
        (application, command)
        for application in getattr(ctx, "applications", None) or ()
        for command in application.commands
        if kind and kind in command.hosted_subject_kinds
    ]
    if not found:
        raise ConfigError(f"No configured application hosts the subject kind '{kind}'.")
    if len(found) > 1:
        claims = ", ".join(f"{one.name} {command.name}" for one, command in found)
        raise ConfigError(f"The subject kind '{kind}' is hosted by several commands: {claims}.")
    return found[0]


def configured_application(ctx: Any, name: str) -> Application:
    """The application this runtime configured as ``name`` (#1150).

    Read off ``ctx.applications``, which the config load built once; nothing is
    re-read from configuration here.

    Raises:
        ConfigError: When this runtime configures no application by that name.
    """
    found = next(
        (one for one in getattr(ctx, "applications", None) or () if one.name == name), None,
    )
    if found is None:
        raise ConfigError(f"No application is configured as '{name}'.")
    return found


def build_applications(
    ctx: Any,
    registrations: dict[str, dict[str, Any]] | None = None,
    *, declarations: Any = (),
) -> tuple[Application, ...]:
    """Return this installation's applications, resolved once.

    Built after the collections a parameter's choices may name, because a
    declaration reading one of them is resolved here rather than later.

    Args:
        ctx: Bootstrap context carrying paths and choice-source collections.
        declarations: Application declarations from the governed installation read.
        registrations: What the installed applications published. None
            discovers them from the environment.

    Returns:
        One :class:`Application` per enabled declaration, in declared order.

    Raises:
        ConfigError: If declarations are not a canonical list, or a parameter names a
            choice source that does not exist.
    """
    declared = declarations
    if declared is None:
        return ()
    if not isinstance(declared, (list, tuple)):
        raise ConfigError(
            "Application database declarations must be a canonical list; "
            f"found {type(declared).__name__}."
        )
    # Discovery answers before any Application is built, so a duplicate claim
    # stops the run rather than producing objects that would have to be undone.
    #
    # Supplied by the caller where the caller already has them -- bootstrap
    # discovers once for the process. Not a second source: the same
    # registrations either way, handed over rather than found again.
    if registrations is None:
        registrations = discover_registrations()
    return tuple(
        _application(_resolved_declaration(entry, ctx), ctx, registrations)
        for entry in (_plain(item) for item in declared)
        if isinstance(entry, dict) and entry.get("enabled", True)
    )


def published_registrations(
    ctx: Any,
    registrations: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """What every installed Python application publishes, as plain definitions.

    Built through the existing :class:`Application` objects so the published
    definition is the one the objects already hold, and independent of which
    applications an installation declares or enables: every registration gets a
    synthetic declaration. Nothing installation-owned (``app_path``,
    ``log_level``, ``settings``, ``ai``) is read or returned.

    Args:
        ctx: Bootstrap context carrying the collections a named choice source
            reads.
        registrations: What the installed applications published. None
            discovers them from the environment.

    Returns:
        One definition per registration, ordered by application name.

    Raises:
        ConfigError: If an object refuses a registration.
    """
    if registrations is None:
        registrations = discover_registrations()
    # The path only satisfies the object's own requirement for one; it is never
    # published.
    declarations = [{"name": name, "app_path": "-"} for name in sorted(registrations)]
    built = build_applications(ctx, registrations, declarations=declarations)
    return [
        _published_application(app, registrations[app.name]) for app in built
    ]


def _declared_facts(parameters: Any) -> dict[str, dict[str, Any]]:
    """The facts a registration declares about a parameter that its object does not hold.

    ``default`` and ``repeatable`` are declared in the registration and read by
    nothing in the object, so they would be lost if the object alone were the
    source. They are kept, keyed by parameter name, for the stored definition.
    """
    facts: dict[str, dict[str, Any]] = {}
    for one in (_plain(item) for item in (parameters or [])):
        if not isinstance(one, dict):
            continue
        kept: dict[str, Any] = {}
        if one.get("default") is not None:
            kept["default"] = one["default"]
        if one.get("repeatable"):
            kept["repeatable"] = True
        if kept:
            facts[str(one.get("name"))] = kept
    return facts


def _published_application(app: Application, registration: dict[str, Any]) -> dict[str, Any]:
    """One application's definition, taken from its object and its registration."""
    cli = registration.get("cli")
    cli = cli if isinstance(cli, dict) else {}
    declared_commands = {
        str(one.get("name")): _declared_facts(one.get("parameters"))
        for one in (_plain(item) for item in (cli.get("commands") or []))
        if isinstance(one, dict)
    }
    application_facts = _declared_facts(cli.get("parameters"))
    return {
        "name": app.name,
        # The object falls back to the name; the published fact is only what was said.
        "label": registration.get("label") or None,
        "entry_point": app.entry_point or None,
        "icon": app.icon or None,
        "panel": app.panel or None,
        "shared_parameters": bool(app.shared_parameters),
        "parameters": [
            _published_parameter(one, application_facts.get(one.name)) for one in app.parameters
        ],
        "parameter_groups": [_published_group(one) for one in app.parameter_groups],
        "commands": [
            _published_command(one, declared_commands.get(one.name, {})) for one in app.commands
        ],
        "operations": [
            {
                "name": one.name,
                "description": one.description,
                "contract_definition": _plain(one.contract_definition),
                "contract_sample": _plain(one.contract_sample),
            }
            for one in app.workflow_operations
        ],
        "capabilities": [
            {
                "capability_key": one.key,
                "description": one.description,
                "target_kinds": list(one.target_kinds),
                "input_contract": _plain(one.input_contract),
                "access": one.access,
            }
            for one in app.capabilities
        ],
    }


def _published_parameter(
    one: ApplicationCommandParameter, declared: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One parameter as the registration tables hold it."""
    usage: dict[str, Any] = {}
    if one.mode_membership:
        usage["mode_membership"] = {group: list(modes) for group, modes in one.mode_membership}
    if one.required_when:
        usage["required_when"] = {group: list(modes) for group, modes in one.required_when}
    usage.update(declared or {})
    named = bool(one._choice_source)
    return {
        "name": one.name,
        "description": one.description or None,
        "value_type": one.value_type or "string",
        "required": bool(one.required),
        "positional": bool(one.positional),
        # Resolved values belong to an installation; only a named source is published.
        "allowed_values": None if named or not one.possible_values else list(one.possible_values),
        "allowed_values_from": one._choice_source or None,
        "placeholder": one.placeholder or None,
        "placement": one.placement or "form",
        "load_object": one.load_object or None,
        "usage_definition": usage or None,
    }


def _published_group(one: ApplicationParameterGroup) -> dict[str, Any]:
    """One parameter group as the registration tables hold it."""
    return {
        "name": one.name,
        "description": one.description or None,
        "mutually_exclusive": bool(one.mutually_exclusive),
        "required": bool(one.required),
        "members": list(one.members),
    }


def _published_command(
    one: ApplicationCommand, declared: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """One command as the registration tables hold it."""
    usage: dict[str, Any] = {}
    if one.invocation == INVOCATION_HOSTED:
        usage["invocation"] = INVOCATION_HOSTED
    if one.mode_groups:
        usage["mode_groups"] = [
            {
                "name": group.name,
                "label": group.label,
                **({"default": group.default} if group.default else {}),
                "modes": [
                    {
                        "name": mode.name,
                        "label": mode.label,
                        **({"icons": list(mode.icons)} if mode.icons else {}),
                    }
                    for mode in group.modes
                ],
            }
            for group in one.mode_groups
        ]
    return {
        "name": one.name,
        "description": one.description or None,
        "invocation": one.invocation,
        "hosted_subject_kinds": list(one.hosted_subject_kinds),
        "usage_definition": usage or None,
        "parameters": [_published_parameter(p, declared.get(p.name)) for p in one.parameters],
        "parameter_groups": [_published_group(g) for g in one.parameter_groups],
    }


def _resolved_declaration(entry: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Resolve only application paths/settings using the existing path owner."""
    settings = entry.get("settings")
    if settings is None:
        settings = {}
    if not isinstance(settings, Mapping):
        from rey_lib.errors.error_utils import AppError
        raise AppError(f"Application {entry.get('name')!r} settings must be a mapping.")
    values = Namespace({"app_path": entry.get("app_path") or "", "settings": dict(settings)})
    resolver = getattr(ctx, "paths", None)
    if resolver is not None:
        _apply_path_resolver(values, resolver)
    return {**entry, "app_path": str(values.app_path), "settings": _plain(values.settings)}


def _application(
    entry: dict[str, Any],
    ctx: Any,
    registrations: dict[str, dict[str, Any]],
) -> Application:
    """One declaration, as the object.

    Two construction paths reach the same object. A Python application takes its
    identity and published capability from its registration and everything else
    from the declaration; an external one, which cannot publish a Python entry
    point, is declared whole.

    Raises:
        ConfigError: If a Python application has no registration, if a
            declaration claims ``python`` where the registry path is the only
            one available to it, or if a Python declaration supplies no
            ``app_path``.
    """
    name = str(entry.get("name") or "")
    if not name:
        raise ConfigError("An application in 'apps' is declared without a name.")

    registration = registrations.get(name)
    declared_type = str(entry.get("type") or entry.get("app_type") or "python")

    if registration is None:
        if declared_type == "python":
            # A Python application exists only through its package. Declaring
            # one the environment does not have would let configuration invent
            # an application, and the capability half would have nowhere to come
            # from.
            raise ConfigError(
                f"Application '{name}' is declared as python but no installed "
                f"distribution registers it under '{REGISTRATION_GROUP}'. "
                "Install it, or declare it as an external application type."
            )
        # External: PowerShell, shell, a command. Declared whole, because there
        # is no package to publish anything.
        return _from_declaration(entry, ctx, name, declared_type)

    if declared_type != "python":
        raise ConfigError(
            f"Application '{name}' registers as a Python application but is "
            f"declared as '{declared_type}'."
        )
    return _from_registration(entry, ctx, name, registration)


def _from_registration(
    entry: dict[str, Any],
    ctx: Any,
    name: str,
    registration: dict[str, Any],
) -> Application:
    """A Python application: published capability, declared configuration.

    The published half is taken from the registration. What the declaration says
    about commands is not merged, not a fallback and cannot override -- an entry
    left behind in the external registry is legacy data, and reading it would keep
    the authority it lost. A registration publishing workflow operations also
    receives the shared ``create_folder`` operation, after its own (backlog 3278).
    """
    registered_name = str(registration.get("name") or "")
    if registered_name != name:
        raise ConfigError(
            f"Application '{name}' is registered under the name "
            f"'{registered_name}'. A registration and a declaration cannot "
            "disagree about which application they describe."
        )

    app_path = str(entry.get("app_path") or "")
    if not app_path:
        # Never recovered from the package. Where importable code lives is not
        # the same question as where the installation runs the application from,
        # and one packaging mode answering it would make the other wrong.
        raise ConfigError(
            f"Application '{name}' declares no 'app_path'. It is installation "
            "configuration and is never reconstructed from package metadata."
        )

    cli = registration.get("cli")
    cli = cli if isinstance(cli, dict) else {}
    parameters = tuple(
        _parameter(one, ctx, name)
        for one in (_plain(item) for item in (cli.get("parameters") or []))
        if isinstance(one, dict)
    )
    operations = _operations(registration, name)
    approved = dict(registration.get("approved_implementations") or {})
    shared_name = _CREATE_FOLDER["name"]
    # Before the test for operations: an approval alone conflicts as well.
    if shared_name in approved or any(op.name == shared_name for op in operations):
        _log.debug("Application %s refused: reason=shared_operation_conflict operation=%s",
                   name, shared_name)
        raise ConfigError(
            f"Application '{name}' already declares or approves '{shared_name}'. "
            "Remove the local registration because the bootstrap supplies this operation."
        )
    if operations:
        operations += _operations({"workflow_operations": [_CREATE_FOLDER]}, name)
        approved[shared_name] = Application.create_folder_implementation
    return Application(
        name=name,
        # THREE SOURCES, IN THAT ORDER. An installation naming an application
        # has said what it calls it there and keeps saying it. Otherwise the
        # distribution's own published name is used -- what an application is
        # called is its fact, the way its icon is. The identifier stands in only
        # when neither said anything, and then it reads like an identifier.
        label=str(entry.get("label") or registration.get("label") or name),
        app_type="python",
        app_path=app_path,
        entry_point=str(registration.get("entry_point") or "main.py"),
        shared_parameters=bool(cli.get("shared_parameters")),
        # From the REGISTRATION: which mark is this application's own is
        # published by the distribution, not chosen by an installation. Two
        # installations running the same application draw the same icon.
        icon=str(registration.get("icon") or ""),
        # From the REGISTRATION, as the icon is: which panel draws it is the
        # distribution's fact about itself.
        panel=str(registration.get("panel") or ""),
        # From the REGISTRATION, as the panel is: which node type its tree node
        # is -- and so which governed actions that node offers -- is the
        # distribution's fact about itself (backlog 1098).
        node_type=str(registration.get("node_type") or ""),
        # From the installation entry, not the registration: how loud this
        # application runs here is this installation's decision.
        log_level=str(entry.get("log_level") or ""),
        # From the installation entry, as the log level is: which AI this
        # application is given here is this installation's setting (#1296).
        ai=_ai_setting(entry, name),
        settings=dict(entry.get("settings") or {}),
        parameters=parameters,
        parameter_groups=_parameter_groups(cli, parameters, name),
        commands=_commands(cli, ctx, name),
        paths=getattr(ctx, "paths", None),
        workflow_operations=operations,
        # From the REGISTRATION, as the operations are: the finished mapping
        # the application built from its own implementations, and the shared one.
        approved_implementations=approved,
        # From the REGISTRATION, beside the operations: the canonical-object
        # capabilities it publishes (#1196 D1).
        capabilities=_capabilities(registration, name),
    )


def _operations(
    registration: dict[str, Any],
    application: str,
) -> tuple[ApplicationOperation, ...]:
    """The operations an application approves for workflow invocation.

    Absent means none approved, which is the safe reading: an application that
    has published nothing has not approved everything.

    Each operation's contract is checked here, once, when the registration is
    read: a definition that is not JSON Schema 2020-12, or a sample that does
    not satisfy it, stops the load rather than surfacing at a workflow's first
    step.

    Raises:
        ConfigError: An operation with no name, one still publishing the
            retired ``parameters`` list, or one whose contract is refused.
    """
    operations: list[ApplicationOperation] = []
    for one in (_plain(item) for item in (registration.get("workflow_operations") or [])):
        if not isinstance(one, dict):
            continue
        name = str(one.get("name") or "")
        if not name:
            raise ConfigError(
                f"Application '{application}' publishes a workflow operation with no name."
            )
        label = f"{application}.{name}"
        if "parameters" in one:
            # Refused rather than ignored: a parameter list left beside a
            # contract would read as a second statement of the same thing.
            raise ConfigError(
                f"Operation '{label}' publishes a parameters list. A workflow "
                "operation publishes contract_definition and contract_sample."
            )
        operation = ApplicationOperation(
            name=name,
            description=str(one.get("description") or ""),
            contract_definition=one.get("contract_definition"),
            contract_sample=one.get("contract_sample"),
        )
        # Checked on the declaration itself, before it joins the registration (#2522).
        operation.check(label)
        operations.append(operation)
    return tuple(operations)


def _capabilities(
    registration: dict[str, Any],
    application: str,
) -> tuple[ApplicationCapability, ...]:
    """The canonical-object capabilities an application publishes (#1196 D1).

    Absent means none. Each declaration is checked here, once, when the
    registration is read, so that only a well-formed declaration can become
    governed or be invoked.

    Raises:
        ConfigError: A key that is not a dotted canonical name or is published
            twice, no target kinds, an empty description, an input contract
            that is not JSON Schema 2020-12, or access other than read | write.
    """
    capabilities: list[ApplicationCapability] = []
    for one in (_plain(item) for item in (registration.get("capabilities") or [])):
        if not isinstance(one, dict):
            continue
        key = str(one.get("key") or "")
        if not _CAPABILITY_KEY.match(key):
            raise ConfigError(
                f"Application '{application}' publishes capability {key!r}; a "
                "capability key is a dotted canonical name such as 'file.text'."
            )
        label = f"{application}.{key}"
        if any(capability.key == key for capability in capabilities):
            raise ConfigError(f"Capability '{label}' is published twice.")
        kinds = one.get("target_kinds")
        target_kinds = tuple(str(kind) for kind in (kinds if isinstance(kinds, list) else []))
        if not target_kinds or not all(target_kinds):
            raise ConfigError(f"Capability '{label}' publishes no target_kinds.")
        description = str(one.get("description") or "")
        if not description.strip():
            raise ConfigError(f"Capability '{label}' publishes no description.")
        access = str(one.get("access") or "")
        capability = ApplicationCapability(
            key=key,
            description=description,
            target_kinds=target_kinds,
            input_contract=one.get("input_contract"),
            access=access,
        )
        # Checked on the declaration itself, before it joins the registration (#2522).
        capability.check(label)
        if access not in CAPABILITY_ACCESS:
            raise ConfigError(
                f"Capability '{label}' declares access {access!r}; access is read or write."
            )
        capabilities.append(capability)
    return tuple(capabilities)


def _ai_setting(entry: dict[str, Any], name: str) -> dict[str, Any]:
    """The application's AI definition as the installation entry carries it (#1296).

    Carried as given and never interpreted here; absent is ordinary and means
    the application defines none.

    Raises:
        ConfigError: When the entry states ``ai`` as something other than a
            mapping.
    """
    given = _plain(entry.get("ai"))
    if given is None:
        return {}
    if not isinstance(given, dict):
        raise ConfigError(
            f"Application '{name}' states 'ai' as {type(given).__name__}; it is a mapping."
        )
    return dict(given)


def _from_declaration(
    entry: dict[str, Any],
    ctx: Any,
    name: str,
    declared_type: str,
) -> Application:
    """An external application, declared whole in the registry."""
    cli = entry.get("cli")
    cli = cli if isinstance(cli, dict) else {}
    operations = _operations(entry, name)
    return Application(
        name=name,
        label=str(entry.get("label") or name),
        app_type=declared_type,
        app_path=str(entry.get("app_path") or ""),
        entry_point=str(entry.get("entry_point") or "main.py"),
        shared_parameters=bool(cli.get("shared_parameters")),
        # From the declaration here, because an external application has no
        # package to publish anything. Absent is ordinary and draws the
        # generic mark.
        icon=str(entry.get("icon") or ""),
        log_level=str(entry.get("log_level") or ""),
        ai=_ai_setting(entry, name),
        settings=dict(entry.get("settings") or {}),
        paths=getattr(ctx, "paths", None),
        parameters=tuple(
            _parameter(one, ctx, name)
            for one in (_plain(item) for item in (cli.get("parameters") or []))
            if isinstance(one, dict)
        ),
        commands=_commands(cli, ctx, name),
        # From the declaration, as the commands are: the operations the catalogue
        # publishes for it, each approved with the one implementation that launches it.
        workflow_operations=operations,
        approved_implementations={
            one.name: Application.external_implementation for one in operations},
    )


#: The parameter whose values are an application's commands, where it declares
#: them that way. Positional, and named for what it carries.
_COMMAND_PARAMETER = "command"


def _commands(
    cli: dict[str, Any],
    ctx: Any,
    application: str,
) -> tuple[ApplicationCommand, ...]:
    """Every command this application offers, however it declared them.

    Two styles are in use, and a consumer should not have to know which:

    - ``cli.commands`` lists them, each with its own parameters;
    - a **positional parameter named ``command``** carries them as its values,
      and the application's own ``cli.parameters`` are what those invocations
      take. Several applications declare only this.

    Both become :class:`ApplicationCommand` objects here, so
    ``Application.commands`` is every executable command and each one carries
    exactly the parameters that invocation takes. Nothing downstream reads the
    positional parameter, and nothing falls back to the application's own
    parameters to work out what a selected command accepts.

    An application declaring **neither** offers no commands. That is not a gap:
    it is invoked with no command word, and its own parameters are what that
    invocation takes.
    """
    listed = tuple(
        _command(one, ctx, application)
        for one in (_plain(item) for item in (cli.get("commands") or []))
        if isinstance(one, dict)
    )
    declared = tuple(
        _parameter(one, ctx, application)
        for one in (_plain(item) for item in (cli.get("parameters") or []))
        if isinstance(one, dict)
    )
    carrier = next(
        (
            one for one in declared
            if one.positional and one.name == _COMMAND_PARAMETER
        ),
        None,
    )
    if listed and carrier is not None:
        # Refused rather than resolved by precedence. Which declaration wins is
        # not something to decide on an application's behalf, and no
        # application declares both today -- so the first one that does says so
        # at load rather than quietly losing half its commands.
        raise ConfigError(
            f"Application '{application}' declares commands both under "
            "'cli.commands' and as the values of its positional 'command' "
            "parameter. One or the other."
        )
    if listed:
        return listed
    if carrier is None:
        return ()
    # The command word is chosen, not filled in: it is what the others belong
    # to, so it is not one of them.
    takes = tuple(one for one in declared if one is not carrier)
    # Each value may state how its command is invoked (#1166), as a listed
    # command does: the same ApplicationCommand whichever syntax declared it.
    invoked = _value_invocations(cli, application)
    return tuple(
        ApplicationCommand(name=value, parameters=takes,
                           invocation=invoked.get(value, (INVOCATION_RUN, ()))[0],
                           hosted_subject_kinds=invoked.get(value, (INVOCATION_RUN, ()))[1])
        for value in carrier.possible_values
    )


def _value_invocations(
    cli: dict[str, Any], application: str,
) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Each stated command value's invocation and hosted subject kinds (#1166, #1218)."""
    for one in (_plain(item) for item in (cli.get("parameters") or [])):
        if isinstance(one, dict) and _is_command_carrier(one):
            return {
                name: (invocation, kinds)
                for name, invocation, kinds in (
                    _possible_value(value, application, one)
                    for value in (one.get("possible_values") or [])
                )
            }
    return {}


def _hosted_subject_kinds(
    value: Any, invocation: str, application: str, where: str,
) -> tuple[str, ...]:
    """A command's declared hosted subject kinds, empty when absent (#1218).

    Raises:
        ConfigError: When they are not a list of non-empty names, or are declared
            on a command that is not hosted.
    """
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(
            isinstance(one, str) and one for one in value):
        raise ConfigError(
            f"Application '{application}' {where} declares hosted_subject_kinds that "
            "are not a list of subject kind names."
        )
    if invocation != INVOCATION_HOSTED:
        raise ConfigError(
            f"Application '{application}' {where} declares hosted_subject_kinds but is "
            f"invoked '{invocation}'; only a hosted command hosts subjects."
        )
    return tuple(value)


def _is_command_carrier(entry: dict[str, Any]) -> bool:
    """Whether a parameter declaration is the positional one carrying the commands."""
    return bool(entry.get("positional")) and entry.get("name") == _COMMAND_PARAMETER


def _invocation(value: Any, application: str, where: str) -> str:
    """A declared invocation, ``run`` when absent.

    Raises:
        ConfigError: When it is anything but ``run`` or ``hosted``.
    """
    if value is None:
        return INVOCATION_RUN
    if value not in _INVOCATIONS:
        raise ConfigError(
            f"Application '{application}' {where} declares invocation {value!r}; "
            f"one of {sorted(_INVOCATIONS)}."
        )
    return str(value)


def _possible_value(
    value: Any, application: str, entry: dict[str, Any],
) -> tuple[str, str, tuple[str, ...]]:
    """One stated possible value, as its name, invocation and hosted subject kinds.

    A value is stated as itself (its name, invoked ``run``) or as an object
    ``{name, invocation?, hosted_subject_kinds?}`` (#1166, #1218). Only the
    command carrier's values may state an invocation or hosted subject kinds --
    on any other parameter they would mean nothing -- and an object with any
    other shape is refused rather than interpreted.

    Raises:
        ConfigError: When an object value has no name, an unknown key, an
            invocation outside ``run`` / ``hosted``, an invocation or hosted
            subject kinds on a parameter that does not carry commands, or hosted
            subject kinds on a command that is not hosted.
    """
    parameter = entry.get("name")
    if not isinstance(value, dict):
        if isinstance(value, (list, tuple, set)):
            raise ConfigError(
                f"Application '{application}' parameter '{parameter}' states a "
                "possible value that is neither a value nor a {name, invocation} object."
            )
        return str(value), INVOCATION_RUN, ()
    unknown = sorted(set(value) - {"name", "invocation", "hosted_subject_kinds"})
    name = value.get("name")
    if unknown or not isinstance(name, str) or not name:
        raise ConfigError(
            f"Application '{application}' parameter '{parameter}' states a possible "
            "value object that is not {name, invocation?, hosted_subject_kinds?}"
            + (f" (unknown {unknown})" if unknown else " (it needs a name)") + "."
        )
    if ({"invocation", "hosted_subject_kinds"} & set(value)) and not _is_command_carrier(entry):
        raise ConfigError(
            f"Application '{application}' parameter '{parameter}' states an "
            "invocation or hosted subject kinds on a value that is not a command."
        )
    where = f"command value '{name}'"
    invocation = _invocation(value.get("invocation"), application, where)
    return name, invocation, _hosted_subject_kinds(
        value.get("hosted_subject_kinds"), invocation, application, where)


def _command(entry: dict[str, Any], ctx: Any, application: str) -> ApplicationCommand:
    """One command declaration, as the object.

    The mode groups are built first, because every parameter's membership is
    checked against them: a membership naming a group nobody declared is a typo
    that would otherwise hide a field forever.
    """
    name = str(entry.get("name") or "")
    invocation = _invocation(entry.get("invocation"), application, f"command '{name}'")
    groups = _mode_groups(entry, application, name)
    parameters = tuple(
        _parameter(one, ctx, application, name, groups)
        for one in (_plain(item) for item in (entry.get("parameters") or []))
        if isinstance(one, dict)
    )
    return ApplicationCommand(
        name=name,
        description=str(entry.get("description") or ""),
        parameters=parameters,
        mode_groups=groups,
        parameter_groups=_parameter_groups(entry, parameters, application, name),
        invocation=invocation,
        hosted_subject_kinds=_hosted_subject_kinds(
            entry.get("hosted_subject_kinds"), invocation, application, f"command '{name}'"),
    )


def _parameter_groups(
    entry: dict[str, Any],
    parameters: tuple[ApplicationCommandParameter, ...],
    application: str,
    command: str = "",
) -> tuple[ApplicationParameterGroup, ...]:
    """One scope's parameter groups, each checked against that scope's parameters.

    Raises:
        ConfigError: A group with no name, a duplicate group name, a group
            still nesting its members' declarations, no members, a member that
            is not a parameter of the same scope, or a parameter in two groups.
            Each would publish a group the parser does not have.
    """
    where = f"Application '{application}'" + (f" command '{command}'" if command else "")
    declared = {one.name for one in parameters}
    built: list[ApplicationParameterGroup] = []
    grouped: set[str] = set()
    for item in (_plain(one) for one in (entry.get("parameter_groups") or [])):
        if not isinstance(item, dict):
            continue
        group = str(item.get("name") or "")
        if not group:
            raise ConfigError(f"{where} declares a parameter group with no name.")
        if any(one.name == group for one in built):
            raise ConfigError(f"{where} declares parameter group '{group}' more than once.")
        if "parameters" in item:
            # Refused rather than read: members declared inside a group are
            # invisible to every reader of the scope's parameters.
            raise ConfigError(
                f"{where} parameter group '{group}' nests parameter declarations. "
                "Declare them as parameters of the same scope and name them under "
                "'members'."
            )
        members = tuple(str(one) for one in (item.get("members") or ()))
        if not members:
            raise ConfigError(f"{where} parameter group '{group}' names no members.")
        unknown = [one for one in members if one not in declared]
        if unknown:
            raise ConfigError(
                f"{where} parameter group '{group}' names {', '.join(unknown)}, "
                "which this scope does not declare as parameters."
            )
        twice = [one for one in members if one in grouped]
        if twice:
            raise ConfigError(
                f"{where} parameter group '{group}' names {', '.join(twice)}, "
                "already a member of another group."
            )
        grouped.update(members)
        built.append(ApplicationParameterGroup(
            name=group,
            description=str(item.get("description") or ""),
            mutually_exclusive=bool(item.get("mutually_exclusive")),
            required=bool(item.get("required")),
            members=members,
        ))
    return tuple(built)


def _mode_groups(
    entry: dict[str, Any],
    application: str,
    command: str,
) -> tuple[ApplicationModeGroup, ...]:
    """One command's exclusive choices, refused rather than repaired.

    Raises:
        ConfigError: A group with no name or no modes, a duplicate group name,
            a duplicate mode within one group, or a default naming a mode the
            group does not declare. Each would present a reader with a chooser
            that cannot work, and none is recoverable by guessing.
    """
    built: list[ApplicationModeGroup] = []
    for item in (_plain(one) for one in (entry.get("mode_groups") or [])):
        if not isinstance(item, dict):
            continue
        group = str(item.get("name") or "")
        where = f"Application '{application}' command '{command}'"
        if not group:
            raise ConfigError(f"{where} declares a mode group with no name.")
        if any(one.name == group for one in built):
            raise ConfigError(
                f"{where} declares mode group '{group}' more than once. A group "
                "name identifies one choice, or a membership naming it cannot "
                "say which."
            )
        modes = tuple(
            ApplicationMode(
                name=str(mode.get("name") or ""),
                label=str(mode.get("label") or ""),
                # Order is the meaning, so the sequence is carried as declared
                # and nothing here sorts, de-duplicates or validates a name. What
                # a mark is called is the drawing surface's vocabulary, and a
                # name it does not carry is its own fallback to make.
                icons=tuple(
                    str(one) for one in (mode.get("icons") or ()) if str(one)
                ),
            )
            for mode in (_plain(one) for one in (item.get("modes") or []))
            if isinstance(mode, dict) and mode.get("name")
        )
        if not modes:
            raise ConfigError(
                f"{where} mode group '{group}' declares no modes. A chooser "
                "with nothing to choose is not a choice."
            )
        named = [one.name for one in modes]
        if len(set(named)) != len(named):
            raise ConfigError(
                f"{where} mode group '{group}' declares a mode more than once: "
                f"{', '.join(sorted(named))}."
            )
        default = str(item.get("default") or "")
        if default and default not in named:
            raise ConfigError(
                f"{where} mode group '{group}' defaults to '{default}', which "
                f"it does not declare. Its modes are: {', '.join(named)}."
            )
        built.append(ApplicationModeGroup(
            name=group,
            label=str(item.get("label") or ""),
            default=default or named[0],
            modes=modes,
        ))
    return tuple(built)


def _parameter(
    entry: dict[str, Any],
    ctx: Any,
    application: str,
    command: str = "",
    groups: tuple[ApplicationModeGroup, ...] = (),
) -> ApplicationCommandParameter:
    """One parameter declaration, with its choices and memberships resolved."""
    name = str(entry.get("name") or "")
    return ApplicationCommandParameter(
        name=name,
        value_type=str(entry.get("value_type") or ""),
        required=bool(entry.get("required")),
        description=str(entry.get("description") or ""),
        positional=bool(entry.get("positional")),
        possible_values=_choices(entry, ctx, application),
        _choice_source=str(entry.get("possible_values_from") or ""),
        mode_membership=_membership(
            entry, "mode_membership", application, command, name, groups,
        ),
        required_when=_membership(
            entry, "required_when", application, command, name, groups,
        ),
        placeholder=str(entry.get("placeholder") or ""),
        placement=str(entry.get("placement") or "form"),
        # No default of its own: absent means the declaration says nothing
        # about which object, which is what every parameter declared before
        # this existed says.
        load_object=str(entry.get("load_object") or ""),
    )


def _membership(
    entry: dict[str, Any],
    key: str,
    application: str,
    command: str,
    parameter: str,
    groups: tuple[ApplicationModeGroup, ...],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """One ``{group: [mode, ...]}`` declaration, checked against the groups.

    Fails closed on a name nothing declares, because the consequence of a typo
    is a field that is never active and never explains why.

    Raises:
        ConfigError: Naming the group or mode that does not exist, and what the
            command actually declares.
    """
    declared = _plain(entry.get(key)) or {}
    if not isinstance(declared, dict):
        raise ConfigError(
            f"Application '{application}' command '{command}' parameter "
            f"'{parameter}' declares '{key}' as {type(declared).__name__}. It "
            "maps a mode group name to the modes within it."
        )
    known = {one.name: {mode.name for mode in one.modes} for one in groups}
    built: list[tuple[str, tuple[str, ...]]] = []
    for group, modes in declared.items():
        where = (
            f"Application '{application}' command '{command}' parameter "
            f"'{parameter}' {key}"
        )
        if str(group) not in known:
            raise ConfigError(
                f"{where} names mode group '{group}', which this command does "
                f"not declare. Declared: {', '.join(sorted(known)) or 'none'}."
            )
        named = tuple(str(one) for one in (modes or ()))
        unknown = [one for one in named if one not in known[str(group)]]
        if unknown:
            raise ConfigError(
                f"{where} names mode(s) {', '.join(unknown)} in group "
                f"'{group}', which declares: "
                f"{', '.join(sorted(known[str(group)]))}."
            )
        built.append((str(group), named))
    return tuple(built)


def _choices(entry: dict[str, Any], ctx: Any, application: str) -> tuple[str, ...]:
    """What this parameter's choices are, resolved now.

    A declaration either states them or names where they come from. Naming a
    source is what replaced an application checked by name in shared code: the
    configuration says which collection its choices are, and this resolves that
    for every application without knowing any of them.
    """
    named = str(entry.get("possible_values_from") or "").strip()
    if not named:
        # A stated value is itself or a {name, invocation?} object (#1166); the
        # choices are the names either way.
        return tuple(
            _possible_value(value, application, entry)[0]
            for value in (entry.get("possible_values") or [])
        )
    registry = _REGISTRY_CHOICES.get(named)
    if registry is not None:
        return tuple(sorted(registry(ctx)))
    collection = _CHOICE_SOURCES.get(named)
    if collection is None:
        raise ConfigError(
            f"Application '{application}' parameter '{entry.get('name')}' names "
            f"choice source '{named}', which is not one of: "
            f"{', '.join(sorted({*_CHOICE_SOURCES, *_REGISTRY_CHOICES}))}."
        )
    members = getattr(ctx, collection, None)
    if members is None:
        raise ConfigError(
            f"Application '{application}' parameter '{entry.get('name')}' resolves "
            f"its choices from '{named}', which is not on the context. "
            "Applications are built after the collections they read."
        )
    selected = _CHOICE_FILTERS.get(named)
    return _member_names(selected(members) if selected else members)


def _member_names(members: Any) -> tuple[str, ...]:
    """A collection's members, as the values a choice offers.

    The member's own name, sorted -- the projection the Console's enrichment
    already used, kept so the generic resolver answers what the one it replaces
    answered.
    """
    named = [
        str(member.get("name") or "")
        for member in (_plain(item) for item in (members or []))
        if isinstance(member, dict) and member.get("name")
    ]
    return tuple(sorted(named))


def allowed_values(definition: Any) -> list[Any]:
    """The accepted values of one bounded Python definition, in a deterministic order.

    The definition stays its owner's: this only reads it, so a declaration
    (``possible_values``, a contract ``enum``, ``choices=``) offers exactly what
    the owner's own code accepts, never a second list. Values keep their types.

    - a mapping: its keys, in declaration order;
    - an ``Enum`` class: its members' values, in declaration order;
    - a list or tuple: its members, in order;
    - a set or frozenset: its members, ordered by their text so the order is stable.

    Raises:
        ConfigError: When the definition is a string or any other type.
    """
    if isinstance(definition, type) and issubclass(definition, Enum):
        return [member.value for member in definition]
    if isinstance(definition, Mapping):
        return list(definition)
    if isinstance(definition, (list, tuple)):
        return list(definition)
    if isinstance(definition, (set, frozenset)):
        return sorted(definition, key=str)
    raise ConfigError(
        f"allowed_values reads a mapping, an Enum, or a list, tuple or set; "
        f"not {type(definition).__name__}."
    )


def _plain(value: Any) -> Any:
    """One configuration item as plain data, without resolving anything."""
    from rey_lib.config.inventory import to_plain_data

    return to_plain_data(value)
