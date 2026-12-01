"""
First-class analysis domain types: the analysis contract and its loader.

Domain model
------------
AnalysisContractSpec
    Parsed domain-specific fields from the analysis contract frontmatter.
    Declares what data the contract expects, how to prepare it, and what
    output schema to validate against.
AnalysisContract
    A fully loaded contract — both base fields (name, version, hash, body)
    and domain spec in one object.

Analysis contract frontmatter
------------------------------
Beyond the three required base fields (name, version, effective_date),
analysis contracts support the following optional domain fields::

    source_type: sql | csv | excel | text | any
    allowed_columns:
      - col_a
      - col_b
    required_filters:
      - column: status
        operator: "=="
        value: "active"
    max_rows: 500
    sampling:
      method: random      # head | tail | random
      seed: 42
    redaction:
      - column: customer_id
        mask: "[CUSTOMER]"
    output_schema:
      type: object
      properties:
        total: {type: number}

All fields default to permissive values when omitted (all columns allowed,
no filters, head sampling, 200 rows, no redaction).

Public API
----------
AnalysisContractSpec
AnalysisContract
parse_analysis_contract(text, fmt)
analysis_contract(control, name)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from rey_lib.ai.errors import AIConfigurationError
from rey_lib.analysis.contract import Contract, parse_contract
from rey_lib.logs.app_logger import AppLogger

__all__ = [
    "AnalysisContractSpec",
    "AnalysisContract",
    "analysis_contract",
    "parse_analysis_contract",
]

_logger = AppLogger(__name__)

# Permitted source type values.
_VALID_SOURCE_TYPES = frozenset({"sql", "csv", "excel", "text", "any"})

# Permitted sampling methods.
_VALID_SAMPLING_METHODS = frozenset({"head", "tail", "random"})


# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AnalysisContractSpec:
    """Domain-specific fields parsed from an analysis contract's frontmatter.

    Attributes
    ----------
    source_type : str
        Expected data origin: ``sql``, ``csv``, ``excel``, ``text``, or ``any``.
    allowed_columns : list[str]
        Columns the LLM is permitted to see.  Empty list = all columns allowed.
    required_filters : list[dict[str, Any]]
        Row-level predicates applied before sampling.  Each dict requires
        ``column``, ``operator``, and ``value`` keys.
    max_rows : int
        Maximum rows sent to the LLM after sampling.
    sampling_method : str
        Row selection strategy: ``head``, ``tail``, or ``random``.
    sampling_seed : Optional[int]
        Random seed for ``random`` sampling.  None = non-deterministic.
    redaction : list[dict[str, str]]
        Column-level masking rules.  Each dict has ``column`` and ``mask``.
    output_schema : Optional[dict[str, Any]]
        JSON Schema dict for LLM output validation.  None = no validation
        (runner falls back to a sidecar ``.schema.json`` if present).
    """

    source_type:      str                      = "any"
    allowed_columns:  list[str]                = field(default_factory=list)
    required_filters: list[dict[str, Any]]     = field(default_factory=list)
    max_rows:         int                      = 200
    sampling_method:  str                      = "head"
    sampling_seed:    Optional[int]            = None
    redaction:        list[dict[str, str]]     = field(default_factory=list)
    output_schema:    Optional[dict[str, Any]] = None
    output_format:    str                      = "json"
    artifact_type:    str                      = ""


@dataclass(frozen=True)
class AnalysisContract:
    """A fully loaded analysis contract.

    Combines the base ``Contract`` (name, version, hash, path, body) with
    the parsed domain ``AnalysisContractSpec``.

    Attributes
    ----------
    base : Contract
        Loaded base contract with frontmatter and body.
    spec : AnalysisContractSpec
        Parsed domain-specific preparation and validation rules.
    """

    base: Contract
    spec: AnalysisContractSpec

    @property
    def name(self) -> str:
        """Contract name from frontmatter."""
        return self.base.name

    @property
    def version(self) -> str:
        """Contract version from frontmatter."""
        return self.base.version

    @property
    def path(self) -> Optional[Path]:
        """Where the contract came from when it came from a file; None when stored."""
        return self.base.path

    @property
    def hash(self) -> str:
        """SHA-256 of the full contract text."""
        return self.base.hash


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def analysis_contract(control: Any, name: str) -> AnalysisContract:
    """The installation's analysis contract named ``name``, read when asked.

    The one runtime path to an analysis contract (backlog 903): the contract
    is read on demand from control.analysis_contract through ``control`` --
    the runtime's own Control, whose installation scopes the read -- and
    parsed here. Nothing reads a contract file, and nothing falls back to one.

    Fails closed: no Control, no stored contract by that name, or a stored
    text that declares a different name are each refused by name.

    Parameters
    ----------
    control : Any
        The runtime's Control (``ctx.shared_control``).
    name : str
        The contract's declared name, as the configuration selects it.

    Returns
    -------
    AnalysisContract
        Parsed from the stored text and format.

    Raises
    ------
    ConfigError
        If there is no Control, no such contract, or the stored text names
        another contract.
    AIConfigurationError
        If the stored contract is invalid.
    """
    from rey_lib.errors.error_utils import ConfigError  # noqa: PLC0415

    wanted = str(name or "").strip()
    if not wanted:
        raise ConfigError("An analysis contract must be selected by its name.")
    if control is None:
        raise ConfigError(
            f"Analysis contract '{wanted}' is read from the control database, "
            "and this runtime has none."
        )
    row = control.analysis_contract(wanted)
    if row is None:
        raise ConfigError(
            f"Installation {getattr(control, 'installation_id', None)} has no "
            f"analysis contract named '{wanted}' in control.analysis_contract."
        )
    contract = parse_analysis_contract(str(row["contract_text"]), str(row["format"]))
    if contract.name != wanted:
        raise ConfigError(
            f"Stored analysis contract '{wanted}' declares the name "
            f"'{contract.name}'; the stored name and the text must agree."
        )
    return contract


def parse_analysis_contract(text: str, fmt: str) -> AnalysisContract:
    """Parse and validate an analysis contract's raw text.

    Reads the base contract fields (name, version, effective_date, body,
    hash) then extracts domain-specific preparation rules from
    ``raw_frontmatter``.  All domain fields are optional — contracts that
    omit them behave like plain runner contracts with permissive defaults.

    Parameters
    ----------
    text : str
        The complete raw contract text.
    fmt : str
        Its serialization: ``yaml`` or ``markdown``.

    Returns
    -------
    AnalysisContract
        Loaded contract with base fields and domain spec.

    Raises
    ------
    AIConfigurationError
        If the base contract is invalid or domain fields have illegal values.
    """
    from rey_lib.errors.error_utils import ConfigError  # noqa: PLC0415

    try:
        base = parse_contract(text, fmt)
    except ConfigError as exc:
        raise AIConfigurationError(str(exc)) from exc

    fm = base.raw_frontmatter

    source_type = str(fm.get("source_type", "any")).lower()
    if source_type not in _VALID_SOURCE_TYPES:
        raise AIConfigurationError(
            f"Contract '{base.name}': source_type '{source_type}' is not valid. "
            f"Choose one of: {sorted(_VALID_SOURCE_TYPES)}"
        )

    sampling_cfg    = fm.get("sampling") or {}
    sampling_method = str(sampling_cfg.get("method", "head")).lower()
    if sampling_method not in _VALID_SAMPLING_METHODS:
        raise AIConfigurationError(
            f"Contract '{base.name}': sampling.method '{sampling_method}' is not valid. "
            f"Choose one of: {sorted(_VALID_SAMPLING_METHODS)}"
        )

    raw_seed    = sampling_cfg.get("seed")
    sampling_seed: Optional[int] = int(raw_seed) if raw_seed is not None else None

    output_cfg = fm.get("output") or {}

    spec = AnalysisContractSpec(
        source_type      = source_type,
        allowed_columns  = list(fm.get("allowed_columns") or []),
        required_filters = list(fm.get("required_filters") or []),
        max_rows         = int(fm.get("max_rows", 200)),
        sampling_method  = sampling_method,
        sampling_seed    = sampling_seed,
        redaction        = list(fm.get("redaction") or []),
        output_schema    = fm.get("output_schema"),
        output_format    = str(
            output_cfg.get("format", fm.get("output_format", "json"))
        ).lower(),
        artifact_type    = str(
            output_cfg.get("artifact_type", fm.get("artifact_type", ""))
        ).lower(),
    )

    return AnalysisContract(base=base, spec=spec)
