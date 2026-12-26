"""
The data a source hands to the analysis preparation pipeline.

Public API
----------
SourceData
    One extraction: rows (or raw text), metadata, content hash.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["SourceData"]


@dataclass(frozen=True)
class SourceData:
    """Result of one extraction.

    Tabular input populates ``rows`` and ``columns``; text input populates
    ``raw_text`` and leave rows empty.

    Attributes
    ----------
    rows : list[dict[str, Any]]
        Extracted rows as column → value dicts.  Empty for text sources.
    raw_text : str
        Source text for non-tabular input.  Empty for tabular input.
    columns : list[str]
        Column names present in ``rows``.  Empty for text sources.
    row_count : int
        Number of rows in ``rows`` (0 for text sources).
    source_ref : str
        Human-readable label used in audit records (file name, query hash, …).
    truncated : bool
        True when the source had more rows than were extracted.
    source_hash : str
        SHA-256 of the serialised extracted content.
    """

    rows:        list[dict[str, Any]]
    raw_text:    str
    columns:     list[str]
    row_count:   int
    source_ref:  str
    truncated:   bool
    source_hash: str
