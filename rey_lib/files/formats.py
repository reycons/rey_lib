"""Recognised file formats that hold no records (#1133), and the archive shells (#3118).

Each registered format is a File whose format is known and that is not a
DataFile: it has text, it can be moved and governed, and it has no records to
read. Each holds only what its format adds; for now that is its type.

ArchiveFile (abstract) and its ZipFile and TarFile (concrete) are shells of the
file system object model: files that package other files. They are not
registered with ``file_format``, so ``File.for_path`` never returns them, and
they state no identity, property or behaviour yet.
"""

from __future__ import annotations

from rey_lib.files.file import File, file_format

__all__ = ["ArchiveFile", "PythonFile", "TarFile", "TextFile", "YamlFile", "ZipFile"]


@file_format("PYTHON")
class PythonFile(File):
    """A Python source file."""

    @property
    def file_type(self) -> str:
        """The PYTHON format token."""
        return "PYTHON"


@file_format("YAML")
class YamlFile(File):
    """A YAML document."""

    @property
    def file_type(self) -> str:
        """The YAML format token."""
        return "YAML"


@file_format("TEXT")
class TextFile(File):
    """A plain text file."""

    @property
    def file_type(self) -> str:
        """The TEXT format token."""
        return "TEXT"


class ArchiveFile(File):
    """Abstract shell (#3118): a file that packages other files.

    Not a registered format: File.for_path never returns it. It states no
    identity, property or behaviour yet.
    """


class ZipFile(ArchiveFile):
    """Concrete shell (#3118): a ZIP archive.

    Not a registered format: File.for_path never returns it. It states no
    identity, property or behaviour yet.
    """


class TarFile(ArchiveFile):
    """Concrete shell (#3118): a tar archive.

    Not a registered format: File.for_path never returns it. It states no
    identity, property or behaviour yet.
    """
