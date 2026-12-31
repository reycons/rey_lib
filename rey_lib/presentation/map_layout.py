"""The layout of one Map (#1492, #1482 D4): its geometry per scope, the saved geometry
and its revision, the validation of an edit, and their persistence through the
Control the Map was constructed with.

    MapLayoutScope    which arrangement: the reading and its focus, as commands name it
    MapLayout         the arrangements of one Map, held, edited, saved and loaded

The Map retains one MapLayout for its lifetime and delegates every layout operation
to it. The Map's subject is part of a saved arrangement's identity -- the persistence
read is asked by it -- but not of the scope a layout command names.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, ClassVar

from rey_lib.errors.error_utils import ConfigError

__all__ = ["MapLayout", "MapLayoutScope"]


@dataclass(frozen=True)
class MapLayoutScope:
    """Which arrangement of a Map: its reading and its focus, exactly as given -- every
    identifier and its order kept, so saved layouts keep their keys.

    It owns what of a focus is not the arrangement's: the immediate neighbours an
    object shows are a visibility the arrangement is the same with.
    """

    #: The focus key never part of an arrangement (#1462).
    NOT_ARRANGED: ClassVar[frozenset[str]] = frozenset({"shown_neighbours"})

    reading: str
    #: The focus, as its canonical JSON text: immutable, and exactly what is persisted.
    focus_text: str

    @classmethod
    def of(cls, reading: str, focus: dict[str, Any]) -> "MapLayoutScope":
        """The arrangement a Map's reading and focus are of."""
        return cls(reading, json.dumps({key: value for key, value in focus.items()
                                        if key not in cls.NOT_ARRANGED}))

    @classmethod
    def given(cls, scope: Any) -> "MapLayoutScope":
        """The arrangement a layout command names, as it names it.

        Raises:
            ConfigError: When the command names no arrangement.
        """
        if not isinstance(scope, dict) or set(scope) != {"reading", "focus"} \
                or not isinstance(scope["focus"], dict):
            raise ConfigError("This map has not opened the requested layout scope.")
        return cls(str(scope["reading"]), json.dumps(scope["focus"]))

    @property
    def focus(self) -> dict[str, Any]:
        """Its focus, a copy."""
        return json.loads(self.focus_text)

    @property
    def key(self) -> str:
        """Its identity among a Map's arrangements: its dictionary's sorted JSON."""
        return json.dumps(self.to_dict(), sort_keys=True)

    def to_dict(self) -> dict[str, Any]:
        """It as a layout command names it."""
        return {"reading": self.reading, "focus": self.focus}


class MapLayout:
    """The arrangements of one Map: each scope's current geometry, its saved geometry
    and revision, held from the first read and written only by Save."""

    #: What a geometry edit must hold, and everything it may.
    REQUIRED: ClassVar[frozenset[str]] = frozenset({"elements", "positions", "pan", "zoom"})
    #: ``routes``: the reader's routing of the lines they moved (#1426), by line id --
    #: held by layouts saved before #1456, read and ignored. ``widths``: the width the
    #: reader dragged a panel to (#1459), by panel id; ``heights``, the height (#1773).
    #: A pill is a display object whose position is in ``positions`` like any other: no
    #: geometry distinguishes the pills a reader placed by hand (#1745 retired ``placed``).
    ALLOWED: ClassVar[frozenset[str]] = REQUIRED | {"viewport", "routes", "widths", "heights"}

    def __init__(self, control: Any, subject: dict[str, Any]) -> None:
        """The layout of the Map of ``subject``, persisted through ``control``."""
        #: The shared Control its reads and writes go through.
        self._control = control
        #: The Map's subject, by reference: part of every saved arrangement's identity.
        self._subject = subject
        #: Each scope's arrangement, by its key: geometry, saved geometry, revision.
        self._held: dict[str, dict[str, Any]] = {}

    def _arrangement(self, scope: MapLayoutScope, current: MapLayoutScope) -> dict[str, Any]:
        """The held arrangement of ``scope``, read the first time it is asked for.

        Raises:
            ConfigError: When ``scope`` is not the Map's ``current`` one and was never read.
        """
        if scope.key not in self._held:
            if scope.key != current.key:
                raise ConfigError("This map has not opened the requested layout scope.")
            row = self._control.map_layout(scope.reading, self._subject, scope.focus)
            geometry = row["geometry"] if row else None
            self._held[scope.key] = {"geometry": geometry, "saved": geometry,
                                     "revision": int(row["revision"]) if row else 0}
        return self._held[scope.key]

    def edit(self, geometry: Any, scope: MapLayoutScope, current: MapLayoutScope) -> None:
        """Hold a reported geometry edit; only Save writes it.

        Raises:
            ConfigError: When it is no complete, finite geometry, or holds more.
        """
        if not isinstance(geometry, dict) or not self.REQUIRED <= geometry.keys():
            raise ConfigError("A map layout edit requires its graph geometry.")
        if geometry.keys() - self.ALLOWED:
            raise ConfigError("A map layout contains geometry only.")
        try:
            copied = json.loads(json.dumps(geometry, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ConfigError("A map layout must contain finite JSON geometry.") from exc
        self._arrangement(scope, current)["geometry"] = copied

    def save(self, scope: MapLayoutScope, current: MapLayoutScope) -> None:
        """Save the held geometry and re-read its authoritative revision.

        Raises:
            ConfigError: When nothing is held to save, or the save cannot be read back.
        """
        held = self._arrangement(scope, current)
        if held["geometry"] is None:
            raise ConfigError("This map has no geometry to save.")
        self._control.save_map_layout(scope.reading, self._subject, scope.focus,
                                      held["geometry"], held["revision"])
        row = self._control.map_layout(scope.reading, self._subject, scope.focus)
        if row is None:
            raise ConfigError("The saved map layout could not be recovered.")
        held.update(geometry=row["geometry"], saved=row["geometry"], revision=int(row["revision"]))

    def load(self, scope: MapLayoutScope, current: MapLayoutScope) -> None:
        """Hold the saved arrangement again for this scope (#1426); nothing is written.

        Raises:
            ConfigError: When this scope has no saved arrangement.
        """
        held = self._arrangement(scope, current)
        if held["saved"] is None:
            raise ConfigError("This map has no saved layout to open.")
        held["geometry"] = json.loads(json.dumps(held["saved"]))

    def restate(self, names: dict[str, str]) -> None:
        """Replace each old part key with its new one in every held arrangement.

        A saved copy that named an old key is written back alone, at its held
        revision. A held edit is never written.
        """
        def renamed(geometry: Any) -> Any:
            text = json.dumps(geometry)
            for old, new in names.items():
                text = text.replace(old, new)
            restated = json.loads(text)
            # A view is restored only where its element ids match in sorted order.
            if isinstance(restated, dict) and "elements" in restated:
                restated["elements"] = sorted(restated["elements"])
            return restated

        changed = []
        for key, held in self._held.items():
            saved = renamed(held["saved"])
            if saved != held["saved"]:
                changed.append((json.loads(key), held))
            held.update(geometry=renamed(held["geometry"]), saved=saved)
        for scope, held in changed:
            self._control.save_map_layout(scope["reading"], self._subject, scope["focus"],
                                          held["saved"], held["revision"])
            row = self._control.map_layout(scope["reading"], self._subject, scope["focus"])
            if not row:
                raise ConfigError("The saved map layout could not be recovered.")
            held["revision"] = int(row["revision"])

    def projection(self, current: MapLayoutScope) -> dict[str, Any]:
        """The ``current`` arrangement's geometry and the exact commands it permits."""
        held = self._arrangement(current, current)
        scope = current.to_dict()
        actions = [{"role": {"act": "set", "on": "map_layout"},
                    "command": {"command": "map", "action": "edit_layout", "scope": scope},
                    "inputs": {"geometry": ["geometry"]}}]
        if held["geometry"] is not None and held["geometry"] != held["saved"]:
            actions.append({"role": {"act": "save", "on": "map_layout"},
                            "command": {"command": "map", "action": "save", "scope": scope}})
        # Open from save (#1426): only where this scope has a saved arrangement.
        if held["saved"] is not None:
            actions.append({"role": {"act": "load", "on": "map_layout"},
                            "command": {"command": "map", "action": "load", "scope": scope}})
        return {"key": current.key, "revision": held["revision"],
                "geometry": json.loads(json.dumps(held["geometry"])), "actions": actions}
