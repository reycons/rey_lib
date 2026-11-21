"""Reading the ``env`` declaration block: which variable a declaration name means.

Configuration names an environment variable; it never holds what the variable
contains. This module reads the *declarations* only -- the ``env`` block that
maps a declaration name to a variable -- for the context build, which checks
and normalizes references, and for ``rey_lib.secrets.SecretResolver``, which is
the one place a reference becomes a value (#1532). Nothing here reads the
environment or resolves a reference.

The suffix of ``env.<name>`` is a *declaration name*, never the variable name
itself. The two coincide often enough to be mistaken for each other -- a
declaration may well read ``name: OPENAI_API_KEY, env_var: OPENAI_API_KEY`` --
but configuration is free to name them differently, and the declaration block
is what decides.

Public API
----------
ENV_REFERENCE_PREFIX
    How a configured value names an env declaration rather than holding a value.
declaration_map(entries)
    Declaration name -> environment variable name.
"""

from __future__ import annotations

from typing import Any

__all__ = ["ENV_REFERENCE_PREFIX", "declaration_map"]

#: How a configured value names an env declaration rather than holding a value.
ENV_REFERENCE_PREFIX = "env."


def declaration_map(entries: Any) -> dict[str, str]:
    """Build declaration name -> environment variable name from an env block.

    Accepts the block in either shape it takes during a context's life: plain
    dictionaries while the configuration is still raw, and Namespaces once it
    has been finalized. One reader for both is what keeps a reference meaning
    the same thing before and after the context is built.

    Parameters
    ----------
    entries : Any
        The top-level ``env`` block: a list of declarations, each carrying a
        ``name`` and an ``env_var``. Anything else yields an empty map.

    Returns
    -------
    dict[str, str]
        Declaration name to environment variable name. Incomplete declarations
        are skipped rather than half-recorded.
    """
    if not isinstance(entries, (list, tuple)):
        return {}

    declared: dict[str, str] = {}
    for entry in entries:
        name = str(_field(entry, "name") or "").strip()
        env_var = str(_field(entry, "env_var") or "").strip()
        if name and env_var:
            declared[name] = env_var
    return declared


def _field(entry: Any, name: str) -> Any:
    """Read one field from a declaration, mapping or object alike."""
    if isinstance(entry, dict):
        return entry.get(name)
    return getattr(entry, name, None)
