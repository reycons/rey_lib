"""The data formats: Files with record / data semantics (#1133).

One module per format, each registering itself with ``file_format`` so a new
format needs **no change to any existing module**. Which format a path is, and
the registry that answers it, are ``File``'s (``rey_lib.files.file``);
``DataFile`` adds what records mean.

Public API
----------
DataFile            The record contract, a File.
RecordShape         Whether a file holds records, and where.

A structural failure is NOT re-exported here. It is
``rey_lib.data.errors.DataStructureError`` -- a data object's structure being
wrong is not a fact about files, and a convenience alias in this package would
put the file family back in front of it.
"""

from __future__ import annotations

from rey_lib.files.data_file.base import DEFAULT_ENCODING, DataFile, RecordShape

__all__ = [
    "DEFAULT_ENCODING",
    "DataFile",
    "RecordShape",
]
