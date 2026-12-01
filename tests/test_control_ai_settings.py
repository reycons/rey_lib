"""Control's AI settings bindings hand their values over unchanged (#1191, #1296).

A None is carried as None -- for a task it is inheritance -- and nothing is
renamed, defaulted or re-derived on this side of the binding. The scope is the
installation: there is no group key to carry.
"""

from __future__ import annotations

from unittest.mock import patch

from rey_lib.control.control import Control


def _control() -> Control:
    """A Control with no database: only its call seam is exercised."""
    return Control.__new__(Control)


def test_the_configuration_is_read_through_its_binding() -> None:
    rows = [{"installation": "local", "task_key": "search_index",
             "task_profile_key": None, "engines": []}]
    with patch.object(Control, "_call_rows", return_value=rows) as called:
        answered = _control().ai_configuration("local")

    called.assert_called_once_with("get_ai_configuration", {"installation": "local"},
                                   required=True)
    assert answered == rows and answered[0] is not rows[0]


def test_the_engines_available_to_an_installation_ride_on_its_rows() -> None:
    engines = [{"profile_key": "anthropic", "is_enabled": True}]
    rows = [{"installation": "local", "task_key": "search_index", "engines": engines},
            {"installation": "local", "task_key": "generate_sql", "engines": engines}]
    with patch.object(Control, "_call_rows", return_value=rows) as called:
        answered = _control().ai_engine_profiles("local")

    called.assert_called_once_with("get_ai_configuration", {"installation": "local"},
                                   required=True)
    assert answered == engines and answered[0] is not engines[0]


def test_an_installation_with_no_rows_offers_no_engines() -> None:
    with patch.object(Control, "_call_rows", return_value=[]):
        assert _control().ai_engine_profiles("local") == []


def _signed_in_owner(connection: object) -> object:
    """A ConnectionOwner stand-in answering the signed-in configuration connection."""
    class _Owner:
        def configuration_connection(self, ctx: object) -> object:
            return connection
    return _Owner()


def test_installation_defaults_are_written_exactly_as_given() -> None:
    """The change set (#1763) is handed over as given, as the signed-in user."""
    control = _control()
    control._ctx = object()
    connection = object()
    with patch("rey_lib.control.control.connection_owner",
               return_value=_signed_in_owner(connection)), \
            patch.object(Control, "_signed_in_call") as called:
        control.update_ai_installation_defaults(
            "local", {"profile_key": "anthropic", "max_turns": 17, "representation": ""})

    called.assert_called_once_with(connection, "update_ai_installation_defaults", {
        "installation": "local",
        "changes": {"profile_key": "anthropic", "max_turns": 17, "representation": ""},
    })


def test_a_task_is_written_with_its_inherited_values_as_given() -> None:
    """A value stating nothing reaches the routine as given; what it means is the routine's."""
    control = _control()
    control._ctx = object()
    connection = object()
    with patch("rey_lib.control.control.connection_owner",
               return_value=_signed_in_owner(connection)), \
            patch.object(Control, "_signed_in_call") as called:
        control.update_ai_installation_task(
            "local", "search_index", {"profile_key": None, "connection_name": ""})

    called.assert_called_once_with(connection, "update_ai_installation_task", {
        "installation": "local", "task_key": "search_index",
        "changes": {"profile_key": None, "connection_name": ""},
    })


def test_ai_settings_administration_refuses_without_a_signed_in_connection() -> None:
    """No fallback to Control's own connection: administration is the signed-in user's."""
    import pytest
    from rey_lib.errors.error_utils import ConfigError

    control = _control()
    control._ctx = object()
    with patch("rey_lib.control.control.connection_owner",
               return_value=_signed_in_owner(None)), \
            patch.object(Control, "_signed_in_call") as called, \
            pytest.raises(ConfigError, match="signed-in"):
        control.update_ai_installation_defaults("local", {"max_turns": 9})
    called.assert_not_called()
