"""The Workflow Tree of an open Workflow, listed from its live object (#3333).

A Workflow held open is the authority for its own structure, saved or not, so its
nodes are listed from ``workflow.definition`` of the application holding it. A
Workflow that is not open, and every other Tree, is read from the database.
Nothing is held between reads.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

__all__ = ["LiveWorkflowTree"]

_VIEW = "tree.workflows_new_tvw"
_HOLDER = "workflow_app"
_WORKFLOW = "control_workflow"
# What a row of each kind states, as the view states it for a saved part.
_KINDS: dict[str, tuple[str, str]] = {
    "process": ("workflow_process_new", "control_workflow_process"),
    "group": ("workflow_step_group_new", "control_workflow_step_group"),
    "step": ("workflow_step_new", "control_workflow_step"),
}
_MODES = {"parallel": " (Parallel)", "sequential": " (Serial)"}
# What every row takes from the node it is listed under.
_INHERITED = ("tree_group_id", "tree_root_id", "installation", "tree_group_key", "expansion_tvw")


class LiveWorkflowTree:
    """The persisted reader, answering for an open Workflow from its live object."""

    def __init__(self, persisted: Any,
                 source_request: Callable[..., dict[str, Any]]) -> None:
        self._persisted = persisted
        self._source_request = source_request

    def children(self, ctx: Any, record: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows under ``record``: the open Workflow's, or the stored ones."""
        definition = self._definition(record)
        if definition is None:
            return self._persisted.children(ctx, record)
        return self._rows(definition, record)

    def _definition(self, record: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """What the open Workflow of ``record`` is, or None when it is not open."""
        reference = record.get("subject_reference")
        if record.get("expansion_tvw") != _VIEW or not isinstance(reference, Mapping):
            return None
        held = self._source_request({
            "command": "live_object", "application": _HOLDER,
            "reference": dict(reference.get("workflow") or reference)}).get("live_object")
        if held is None:
            return None
        answer = self._source_request(
            {"command": "invoke", "capability": "workflow.definition", "inputs": {}},
            connection=held["connection"])
        return answer["result"]

    @staticmethod
    def _rows(definition: Mapping[str, Any],
              record: Mapping[str, Any]) -> list[dict[str, Any]]:
        """The members ``record`` directly holds, in the order it holds them."""
        parts = [(kind, read) for kind, reads in (
            ("process", definition["processes"]),
            ("group", definition["groups"]),
            ("step", [step for process in definition["processes"] for step in process["steps"]]),
        ) for read in reads]
        keyed = {read["key"]: (kind, read) for kind, read in parts}

        def identity(read: Mapping[str, Any]) -> str:
            """The saved row's id, or the live identity of a part not yet saved."""
            saved = read["governed_id"]
            return str(read["live_guid"] if saved is None else saved)

        if record.get("subject_type") == _WORKFLOW:
            holder = "workflow"
        else:
            holder = next((read["key"] for kind, read in parts
                           if _KINDS[kind][1] == record.get("subject_type")
                           and identity(read) == str(record.get("subject_id"))), None)
        if holder is None:
            return []

        root = f"{record['tree_group_id']}:{record['tree_root_id']}"
        workflow_key = f"{root}:{definition['workflow_id']}"
        rows = []
        for kind, read in sorted((one for one in parts if one[1]["container"] == holder),
                                 key=lambda one: one[1]["order"]):
            process_kind, process = kind, read
            while process_kind != "process":
                process_kind, process = keyed[process["container"]]
            path = f"{workflow_key}:{identity(process)}"
            if kind == "group":
                path += f":g{identity(read)}"
                label, icon = read["name"] + _MODES.get(read["mode"], ""), read["mode"]
                name = read["name"]
            elif kind == "step":
                path += f":{identity(read)}"
                label = name = read["id"]
                icon = None
            else:
                label = name = read["name"]
                icon = read["application_icon"]
            node_type, subject_type = _KINDS[kind]
            rows.append({
                **{column: record.get(column) for column in _INHERITED},
                "node_key": path,
                "parent_node_key": record["node_key"],
                "row_type": "node",
                "node_type": node_type,
                "subject_type": subject_type,
                "subject_id": identity(read),
                "label": label,
                "icon": icon,
                "has_children": any(other["container"] == read["key"] for _, other in parts),
                "sort_order": read["order"],
                "sort_rank": 0,
                "sort_text": name,
                "is_enabled": True,
                "subject_key": None if kind == "group" else "workflow",
                "subject_reference": read["subject_reference"],
            })
        return rows
