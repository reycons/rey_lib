"""A workflow held open, read into the Tree from the object that holds it (#3323).

The persisted Tree states what was saved. While a Workflow is open its live object
is the authority for what it holds, unsaved parts included, so the children of its
records are read from it. The records answered have the persisted view's columns,
so nothing downstream tells the two apart.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

__all__ = ["LiveWorkflowTree"]

_EXPANSION = "tree.workflows_new_tvw"
_APPLICATION = "workflow_app"
_WORKFLOW_KEY = "workflow"

# The view's own words for a Step Group's mode.
_MODES = {"parallel": " (Parallel)", "sequential": " (Serial)"}


class LiveWorkflowTree:
    """The persisted reader, answering an open Workflow's records from the Workflow.

    Args:
        persisted: The persisted Tree's data object.
        request: Asks a source owner: ``request(payload)`` asks the page that asked
            for the Tree, ``request(payload, owner)`` one of its open objects.
    """

    def __init__(self, persisted: Any, request: Callable[..., dict[str, Any]]) -> None:
        self._persisted = persisted
        self._request = request

    def children(self, ctx: Any, record: dict[str, Any]) -> list[dict[str, Any]]:
        """The children of ``record``: the open Workflow's where one is open.

        Raises:
            ConfigError: When the open Workflow cannot be read. The persisted rows
                are never answered in its place: they would not be what is held.
        """
        workflow = self._workflow_of(record)
        if workflow is None:
            return self._persisted.children(ctx, record)
        address = self._request({"command": "live_references", "application": _APPLICATION,
                                 "reference": workflow}).get("holding")
        if not address:
            return self._persisted.children(ctx, record)
        definition = self._request(
            {"command": "invoke", "capability": "workflow.definition", "inputs": {},
             "object": address["object"]}, address["connection"])["result"]
        return self._members(ctx, record, definition)

    @staticmethod
    def _workflow_of(record: dict[str, Any]) -> Optional[dict[str, Any]]:
        reference = record.get("subject_reference")
        if record.get("expansion_tvw") != _EXPANSION or not isinstance(reference, dict):
            return None
        return reference if reference.get("kind") == _WORKFLOW_KEY else reference.get("workflow")

    def _members(self, ctx: Any, record: dict[str, Any],
                 definition: dict[str, Any]) -> list[dict[str, Any]]:
        """The records of what the node ``record`` names holds, in the view's order."""
        root = (f"{record['tree_group_id']}:{record['tree_root_id']}:"
                f"{definition['workflow_id']}")
        processes = definition["processes"]
        groups = definition["groups"]
        steps = [step for process in processes for step in process["steps"]]
        # Each part's node key: its Application's, and under it a group or step, at any depth.
        keys = {_WORKFLOW_KEY: root}
        for process in processes:
            keys[process["key"]] = f"{root}:{_identity(process)}"
        for process in processes:
            for kind, parts in (("g", groups), ("", process["steps"])):
                for part in parts:
                    if kind and part.get("process") != process["key"]:
                        continue
                    keys[part["key"]] = f"{keys[process['key']]}:{kind}{_identity(part)}"

        node = str(record.get("node_key") or "")
        holder = next((key for key, node_key in keys.items() if node_key == node), None)
        if holder is None:
            return []
        holding = {part["container"] for part in (*processes, *groups, *steps)}

        def child(part: dict[str, Any], node_type: str, label: str, icon: str) -> dict[str, Any]:
            identity = _identity(part)
            return {**record, "node_key": keys[part["key"]], "parent_node_key": node,
                    "row_type": "node", "node_type": node_type, "label": label, "icon": icon,
                    "has_children": part["key"] in holding,
                    "subject_type": f"control_{node_type.removesuffix('_new')}",
                    "subject_id": identity,
                    "subject_key": None if node_type.endswith("group_new") else _WORKFLOW_KEY,
                    "subject_reference": part["subject_reference"],
                    "sort_order": part["ordinal"], "sort_text": part.get("name") or part.get("id")}

        icons = {one.name: one.icon for one in getattr(ctx, "applications", ()) or ()}
        records = [child(process, "workflow_process_new", process["name"],
                         icons.get(process["application"]) or None)
                   for process in processes if process["container"] == holder]
        records += [child(group, "workflow_step_group_new",
                          group["name"] + _MODES.get(group["mode"], ""), group["mode"])
                    for group in groups if group["container"] == holder]
        records += [child(step, "workflow_step_new", step["id"], None)
                    for step in steps if step["container"] == holder]
        return sorted(records, key=lambda one: (one["sort_order"], str(one["sort_text"])))


def _identity(part: dict[str, Any]) -> str:
    """A part's governed id, or its temporary one while it is unsaved."""
    return str(part["governed_id"] if part["governed_id"] is not None
               else part["key"].split(":", 1)[1])
