"""Delimited files whose header names their columns.

The format validates its observed header before returning records, using one
physical stream for discovery, validation and reading.

**Headerless delimited files are its sibling**, in
``delimited_no_header.py``. They were deliberately absent while the only
reader took the first line as a header whatever the declared type -- a subtype
over that would have been built on a defect. ``DelimitedNoHeaderFile`` does
not use that reader, which is how it reads every line as data.
"""

from __future__ import annotations

from typing import Any

from rey_lib.files.file import file_format, writes_the_authorized_file
from rey_lib.data.errors import DataStructureError
from rey_lib.files.data_file.base import DataFile
from rey_lib.logs import AppLogger, record_file_operation

__all__ = ["DelimitedHeaderFile"]

_logger = AppLogger(__name__)


@file_format("CSV", "DELIMITED_HEADER")
class DelimitedHeaderFile(DataFile):
    """A delimited file whose first line names its columns, in order."""

    @property
    def file_type(self) -> str:
        """Dispatched as CSV, which is what the delimited reader answers to."""
        return "CSV"

    @property
    def declares_structure(self) -> bool:
        """The header is the declaration: every column, in order, before any
        row is read."""
        return True

    def source_structure(self) -> list[str]:
        """Return the observed header using the same bounded discovery as read."""
        from rey_lib.files.csv import CsvReadError

        try:
            columns, _ = self._read_records(structure_only=True)
        except (CsvReadError, OSError, UnicodeError) as exc:
            raise DataStructureError(f"Cannot read structure of '{self.path.name}'.") from exc
        return columns

    def read(self) -> list[dict[str, Any]]:
        """Read records, excluding blank rows and whole repeated headers."""
        _, records = self._read_records()
        return records

    def _read_records(
        self, *, structure_only: bool = False, validate: bool = False,
        expected_columns: list[str] | None = None,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Own header policy and consume one physical stream, closing every exit."""
        from rey_lib.files.csv import CsvRow, _PROLOGUE_LINES, open_csv, parse_delimited_line

        header_line = self.settings.get("header_line")
        required = [header_line] if header_line else list(self.settings.get("required_header") or ())
        classified = (self.classification or {}).get("ordered_headers") or ()
        stream = open_csv(
            self.path, encoding=self.encoding,
            errors=self.settings.get("errors", "replace"),
            delimiter=self.settings.get("delimiter", ","),
            required_header=required, include_all_rows=True,
            data=self._authorized_content(),
        )
        iterator = stream.rows
        # Start the generator before any validation so its finally owns closure.
        first = next(iterator, None)
        try:
            columns: list[str] = []
            row = first
            while row is not None:
                if classified:
                    matched = CsvRow._is_repeated_header(row.fields, classified)
                else:
                    matched = row.physical_line_number == stream.header_line_number
                if matched:
                    columns = [name.strip() for name in row.fields]
                    if header_line is not None:
                        if not CsvRow._is_repeated_header(columns, parse_delimited_line(header_line, stream.delimiter)):
                            columns = []
                    break
                if row.physical_line_number >= _PROLOGUE_LINES:
                    break
                row = next(iterator, None)
            if validate:
                self._validate_columns(columns, expected_columns)
            records: list[dict[str, Any]] = []
            if columns and not structure_only:
                for row in iterator:
                    if row.is_blank or CsvRow._is_repeated_header(row.fields, columns):
                        continue
                    records.append(dict(zip(columns, row.fields)))
            record_file_operation("read", source_path=str(self.path))
            return columns, records
        finally:
            iterator.close()

    def _validate_columns(self, actual: list[str], expected: list[str] | None) -> None:
        """Validate observed structure without projecting expected names onto it."""
        if not actual:
            raise DataStructureError(
                f"'{self.path.name}' has no header matching its declared structure.",
                validation_name="load_header" if expected is not None else "data_file_structure",
            )
        if expected is not None and actual != expected:
            raise DataStructureError(
                f"Header mismatch for '{self.path.name}': column names or order differ.",
                validation_name="load_header",
            )

    @writes_the_authorized_file
    def write(self, rows: list[dict[str, Any]]) -> int:
        """Write the rows, header first, through this format's own writer.

        ``csv.py`` is the declared sole owner of delimited format and
        ``write_delimited_rows`` is its writer; this hands it the path and the
        records and adds nothing. The header and its order come from the first
        record's keys, which is what that writer already reads them from --
        the same order ``declares_structure`` promises on the way in.

        A ``minimal_quoting`` format setting asks for standard quoting of
        fields that need it, instead of writing every value verbatim.

        Raises:
            DataStructureError: When there are no rows: with no first record
                there is no header to write.
        """
        from rey_lib.files.csv import write_delimited_rows

        if not rows:
            raise DataStructureError(f"Cannot write {self!r}: there are no rows.")
        with self._authorized_target("write") as target:
            write_delimited_rows(
                target, rows, minimal_quoting=bool(self.settings.get("minimal_quoting")),
            )
        _logger.debug("Wrote %d row(s) to %r", len(rows), self)
        return len(rows)

    def validate(self, expected_columns: list[str] | None = None) -> None:
        """Validate observed header and optional ordered destination compatibility."""
        from rey_lib.files.csv import CsvReadError

        try:
            self._read_records(structure_only=True, validate=True, expected_columns=expected_columns)
        except (CsvReadError, OSError, UnicodeError) as exc:
            raise DataStructureError(
                f"Cannot read structure of '{self.path.name}'.",
                validation_name="load_header" if expected_columns is not None else "data_file_structure",
            ) from exc

    def read_validated(
        self, expected_columns: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Validate the observed header and read records from one physical stream."""
        _, records = self._read_records(validate=True, expected_columns=expected_columns)
        return records
