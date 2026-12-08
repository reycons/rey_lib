"""A Codebase's source scope decides which files contribute facts (#2568, #1993, #2036).

Contract: with a scope naming the production path, the production file contributes its
facts and a test file beside it contributes none -- not a symbol, not an edge, not even a
file record. The scope is the inclusion decision and the file inventory owns it; the
test globs only classify a file that is inventoried.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rey_lib.repository_map.inventory import in_scope, inventory_files
from rey_lib.repository_map.records import ScanRules
from rey_lib.repository_map.writer import build_repository_map

_PRODUCTION = "pkg/service.py"
_TEST = "tests/test_service.py"
_GIT_STATE = ("main", "0" * 40, "clean")


def _rules() -> ScanRules:
    """Rules that map Python and classify everything under tests/ as a test."""
    return ScanRules(
        ignored_directory_names=frozenset(),
        ignored_path_globs=(),
        language_by_extension={".py": "Python"},
        generated_path_globs=(),
        vendor_path_globs=(),
        test_path_globs=("tests/*",),
    )


@pytest.fixture()
def repository(tmp_path: Path) -> Path:
    """One production file and one test file, each calling something."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / _PRODUCTION).write_text(
        "def served():\n    return helper()\n\n\ndef helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / _TEST).write_text(
        "from pkg.service import served\n\n\ndef test_served():\n    assert served() == 1\n",
        encoding="utf-8")
    return tmp_path


class TestASourceScopeDecidesWhichFilesContributeFacts:
    """The production file contributes; the test file beside it does not."""

    def test_the_inventory_holds_only_the_production_file(self, repository: Path) -> None:
        inventoried = inventory_files(repository, _rules(), ("pkg",))

        assert [record.path for record in inventoried] == [_PRODUCTION]
        assert not any(record.is_test for record in inventoried)

    def test_without_a_scope_the_test_file_is_inventoried_and_classified(
        self, repository: Path,
    ) -> None:
        inventoried = {record.path: record for record in inventory_files(repository, _rules())}

        assert set(inventoried) == {_PRODUCTION, _TEST}
        assert inventoried[_TEST].is_test is True
        assert inventoried[_PRODUCTION].is_test is False

    def test_only_the_production_file_contributes_facts(self, repository: Path) -> None:
        scoped = json.dumps(build_repository_map(
            repository, _rules(), None, scope=("pkg",), repository="fixture",
            git_state=_GIT_STATE).records, default=str)
        whole = json.dumps(build_repository_map(
            repository, _rules(), None, repository="fixture", git_state=_GIT_STATE).records,
            default=str)

        # The scope is what excludes it: the same repository, unscoped, lets the test
        # file contribute, and scoped, nothing names it anywhere in the facts.
        assert _TEST in whole and "test_served" in whole
        assert _PRODUCTION in scoped and "served" in scoped
        assert _TEST not in scoped and "test_served" not in scoped

    @pytest.mark.parametrize("path, owned", [
        ("pkg/service.py", ("pkg",)),
        ("pkg", ("pkg",)),
        ("pkg/sub/deep.py", ("pkg",)),
        ("main.py", ("main.py", "pkg")),
    ])
    def test_a_scope_entry_owns_itself_and_everything_beneath_it(
        self, path: str, owned: tuple[str, ...],
    ) -> None:
        assert in_scope(path, owned) is True

    @pytest.mark.parametrize("path", ["tests/test_service.py", "pkg_other/x.py", "docs/a.md"])
    def test_a_path_outside_every_entry_is_out_of_scope(self, path: str) -> None:
        assert in_scope(path, ("pkg", "main.py")) is False
