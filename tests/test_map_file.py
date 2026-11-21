"""A file on a map is its MapFile, a canonical File (#1493)."""

from __future__ import annotations

from pathlib import Path

import rey_lib.inferred_architecture as package
from rey_lib.files.file import File
from rey_lib.inferred_architecture.map_objects import MapFile
from tests.test_object_map import _schema


def test_a_map_file_is_a_file_and_no_registered_format() -> None:
    """A File subclass as the formats are, built by File's own construction; File's
    one type-resolution path never answers one."""
    held = MapFile("rey_lib/rey_lib/x.py")
    assert isinstance(held, File) and held.relative_path == "rey_lib/rey_lib/x.py"
    assert held.map_identity == ("{apps}", "rey_lib/rey_lib/x.py")
    assert type(File.for_path("x.py")) is not MapFile


def test_its_opening_is_its_configured_identity_and_its_own_focus() -> None:
    """Named by its configured identity, never resolved; a line given is its focus."""
    held = MapFile("rey_lib/rey_lib/x.py")
    assert held.opening() == {"identity": {"kind": "configured_file", "root": "{apps}",
                                           "relative_path": "rey_lib/rey_lib/x.py"}}
    assert held.opening(12)["focus"] == {"line": 12} and held.location["line"] == 12
    assert "focus" not in held.opening(0) and "focus" not in held.opening()


def test_the_map_retains_one_file_per_configured_identity() -> None:
    """A file met again -- from another reading or gesture -- is the one held."""
    held = _schema()
    first = held.hold_file(MapFile("rey_lib/rey_lib/x.py"))
    assert held.hold_file(MapFile("rey_lib/rey_lib/x.py")) is first


def test_no_reading_builds_a_file_opening() -> None:
    """The opening is the MapFile's: no reading states the kind or the root (#1493)."""
    source = (Path(package.__file__).parent / "readings.py").read_text()
    assert "configured_file" not in source and '"{apps}"' not in source
