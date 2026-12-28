"""A workflow operation's published settings contract (backlog 939).

Each application publishes, for every operation a workflow may invoke, two JSON
objects in its registration:

``contract_definition``
    A JSON Schema (2020-12) stating the settings the operation reads: structure,
    nesting, arrays, required fields, types, defaults, allowed values, keyed
    maps, variants and descriptions. It is authoritative for constructing and
    validating the operation's workflow settings, by the front end and by an
    LLM, and it holds no workflow values. A field or group uses ``title`` as its
    prompt. Named scalar choices use ``oneOf`` entries with ``title`` (the prompt)
    and ``const`` (the value the program parses); ordinary ``enum`` remains valid.
    For example, ``{"type": "string", "title": "Read strategy", "oneOf": [
    {"const": "full", "title": "Whole input"},
    {"const": "delta", "title": "Changes only"}]}``. Properties and item schemas
    retain the application's hierarchy; prompts never replace machine keys.

``contract_sample``
    The starter settings a new settings instance copies, conforming to the
    definition.

What a published contract is, and what it says of a value, is stated by the
declarations that publish it (ApplicationOperation and ApplicationCapability, through
their common base ApplicationContract, #2522): their registration is checked when it is
read, and the workflow coordinator asks the operation what a step's effective settings
violate before anything is dispatched. Unsupported settings -- keys a contract does not
define -- are not part of the canonical contract and are never generated from it.
Existing configuration may still carry them, so a caller validating live settings can
tolerate them (``review``) while refusing every other violation (user, 2026-10-13,
backlog 939).

Public API
----------
settings_shape       The declared hierarchy of a schema for the discriminator variant
                     its settings select; read by the form walk on each part of it.
"""

from __future__ import annotations

from typing import Any, Mapping

from jsonschema import Draft202012Validator

__all__ = ["settings_shape"]


def settings_variant(definition: Mapping[str, Any], settings: Any) -> Mapping[str, Any] | None:
    """The one oneOf branch whose discriminator ``settings`` state, or None."""
    if not isinstance(settings, Mapping):
        return None
    branches = []
    for branch in definition.get("oneOf", []):
        selectors = {name: spec for name, spec in branch.get("properties", {}).items()
                     if "const" in spec or "enum" in spec}
        if selectors and all(name in settings and Draft202012Validator(spec).is_valid(settings[name])
                             for name, spec in selectors.items()):
            branches.append(branch)
    return branches[0] if len(branches) == 1 else None


def settings_shape(definition: Mapping[str, Any], settings: Any) -> dict[str, Any]:
    """The declared hierarchy for the currently selected discriminator variant.

    An object's oneOf branches may add properties selected by a const/enum
    property, such as its operation. Select by that declared discriminator even
    while other required values are still being edited. Validation always uses
    the original full contract; this read only describes its active fields.
    """
    shape = dict(definition)
    branch = settings_variant(definition, settings)
    if branch is not None:
        base = definition.get("properties", {})
        shape["properties"] = {**base, **{
            name: (base[name] if name in base and ("const" in spec or "enum" in spec) else spec)
            for name, spec in branch.get("properties", {}).items()}}
        shape["required"] = list(dict.fromkeys([*definition.get("required", []),
                                               *branch.get("required", [])]))
    return shape
