"""Turns successive scene states into change events. No Blender import.

The Blender side hands over a plain dictionary describing the scene (see
``SceneTracker.observe``). Comparing it with the last state that was written
gives object-level events. Changes that keep moving between observations (a
transform drag, a sculpt stroke) are held back until they settle, so one drag
becomes one event instead of dozens; ``settle=False`` writes everything now.

Format 2 adds the modifier stack of each object (``modifiers_changed``) and
the Edit Mode component selection of the active mesh (``edit_selection_changed``),
so a replay can run Edit Mode operations on the same faces.
"""
from __future__ import annotations

import copy
import json

ASPECTS = ("transform", "mesh", "materials", "modifiers")
MAX_SELECTED_IN_EVENT = 64


def _transform(obj):
    return {
        "location": list(obj.get("location") or []),
        "rotation_mode": obj.get("rotation_mode"),
        "rotation": list(obj.get("rotation") or []),
        "scale": list(obj.get("scale") or []),
    }


def _normalize(state):
    state = state or {}
    objects = {}
    for key, obj in (state.get("objects") or {}).items():
        objects[key] = {
            "name": obj.get("name"),
            "type": obj.get("type"),
            "data": obj.get("data"),
            "parent": obj.get("parent"),
            "editing": bool(obj.get("editing")),
            "transform": _transform(obj),
            "mesh": copy.deepcopy(obj.get("mesh")),
            "materials": list(obj.get("materials") or []),
            "modifiers": copy.deepcopy(list(obj.get("modifiers") or [])),
        }
    selected = list(state.get("selected") or [])
    count = state.get("selected_count")
    if not isinstance(count, int) or isinstance(count, bool) or count < len(selected):
        count = len(selected)  # hosts may list only the first names; the count is the whole selection
    return {
        "mode": state.get("mode") or "OBJECT",
        "active": state.get("active"),
        "selected": selected,
        "selected_count": count,
        "objects": objects,
        "edit": copy.deepcopy(state.get("edit")) if isinstance(state.get("edit"), dict) else None,
    }


def _selection(state):
    return state["active"], state["selected"], state.get("selected_count", len(state["selected"]))


def _object_summary(obj):
    out = {
        "object": obj["name"],
        "type": obj["type"],
        "data": obj["data"],
        "parent": obj["parent"],
    }
    out.update(obj["transform"])
    out["materials"] = obj["materials"]
    out["mesh"] = obj["mesh"]
    if obj["modifiers"]:
        out["modifiers"] = obj["modifiers"]
    return out


def _changed_parts(before, after):
    return [k for k in ("location", "rotation_mode", "rotation", "scale") if before.get(k) != after.get(k)]


class SceneTracker:
    """Remembers what has been written and reports what changed since."""

    def __init__(self):
        self._emitted = None
        self._seen = None

    def reset(self, state=None):
        """Take a new baseline without writing anything."""
        self._emitted = _normalize(state) if state is not None else None
        self._seen = copy.deepcopy(self._emitted)

    @property
    def last_state(self):
        return self._seen

    @property
    def has_pending(self):
        """True when a change was observed but is still waiting to settle."""
        if self._emitted is None or self._seen is None:
            return False
        if _selection(self._emitted) != _selection(self._seen):
            return True
        if self._seen.get("edit") is not None and self._seen.get("edit") != self._emitted.get("edit"):
            return True
        for key, seen in self._seen["objects"].items():
            emitted = self._emitted["objects"].get(key)
            if emitted is None:
                continue
            for aspect in ASPECTS:
                if aspect == "mesh" and seen["mesh"] is None:
                    continue
                if emitted[aspect] != seen[aspect]:
                    return True
        return False

    def observe(self, state, settle=True):
        """Compare a new scene state with what was written; return [(event_type, data), ...]."""
        current = _normalize(state)
        if self._emitted is None:
            self.reset(state)
            return []
        emitted = self._emitted
        seen = self._seen or emitted
        events = []

        if current["mode"] != emitted["mode"]:
            events.append(("mode_changed", {"from": emitted["mode"], "to": current["mode"],
                                            "object": current["active"]}))
            emitted["mode"] = current["mode"]

        for key in [k for k in emitted["objects"] if k not in current["objects"]]:
            gone = emitted["objects"].pop(key)
            events.append(("object_removed", {"object": gone["name"], "type": gone["type"]}))

        for key, obj in current["objects"].items():
            old = emitted["objects"].get(key)
            if old is None:
                events.append(("object_added", _object_summary(obj)))
                emitted["objects"][key] = copy.deepcopy(obj)
                continue
            if obj["name"] != old["name"]:
                events.append(("object_renamed", {"from": old["name"], "to": obj["name"]}))
                old["name"] = obj["name"]
            if obj["parent"] != old["parent"]:
                events.append(("parent_changed", {"object": obj["name"], "from": old["parent"],
                                                  "to": obj["parent"]}))
                old["parent"] = obj["parent"]
            old["type"], old["data"], old["editing"] = obj["type"], obj["data"], obj["editing"]
            previous = seen["objects"].get(key)
            for aspect in ASPECTS:
                if obj[aspect] == old[aspect]:
                    continue
                if aspect == "mesh" and obj["mesh"] is None:
                    continue
                stable = previous is not None and previous[aspect] == obj[aspect]
                if settle and not stable:
                    continue
                before, after = old[aspect], copy.deepcopy(obj[aspect])
                if aspect == "transform":
                    events.append(("transform_changed", {"object": obj["name"], "before": before,
                                                         "after": after,
                                                         "changed": _changed_parts(before, after)}))
                elif aspect == "mesh":
                    events.append(("mesh_changed", {"object": obj["name"], "before": before, "after": after}))
                elif aspect == "modifiers":
                    events.append(("modifiers_changed", {"object": obj["name"], "before": before,
                                                         "after": after}))
                else:
                    events.append(("materials_changed", {"object": obj["name"], "before": before,
                                                         "after": after}))
                old[aspect] = after

        selection = _selection(current)
        if selection != _selection(emitted):
            stable = _selection(seen) == selection
            if not settle or stable:
                events.append(("selection_changed", {
                    "selected": current["selected"][:MAX_SELECTED_IN_EVENT],
                    "active": current["active"],
                    "count": current["selected_count"],
                }))
                emitted["active"], emitted["selected"] = current["active"], list(current["selected"])
                emitted["selected_count"] = current["selected_count"]

        edit = current["edit"]
        if edit is None:
            emitted["edit"] = None  # leaving Edit Mode is a mode change, not a selection event
        elif edit != emitted.get("edit"):
            stable = (seen.get("edit") if seen is not None else None) == edit
            if not settle or stable:
                edit_ev = ("edit_selection_changed", copy.deepcopy(edit))
                emitted["edit"] = copy.deepcopy(edit)
                mesh_idx = next(
                    (i for i, (et, ed) in enumerate(events)
                     if et == "mesh_changed" and ed.get("object") == edit.get("object")),
                    None,
                )
                if mesh_idx is not None:
                    events.insert(mesh_idx, edit_ev)
                else:
                    events.append(edit_ev)

        self._seen = current
        return events


def _plain(value, depth=0):
    """A copy of value made only of exact built-in plain types (dict, list, str, int, float, bool, None).

    Exact type checks, no str(), no iteration of subclasses: an unexpected object
    (a Blender pointer, a hostile __str__ or __iter__) becomes "<TypeName>".
    """
    kind = type(value)
    if value is None or kind in (bool, int, str):
        return value
    if kind is float:
        return value if value == value and value not in (float("inf"), float("-inf")) else repr(value)
    if depth < 32 and kind in (list, tuple):
        return [_plain(item, depth + 1) for item in value]
    if depth < 32 and kind is dict:
        return {(key if type(key) is str else "<%s>" % type(key).__name__): _plain(item, depth + 1)
                for key, item in value.items()}
    return "<%s>" % kind.__name__


class OperatorWatcher:
    """Finds operator-history entries that were not there on the previous look.

    Entries are dicts with "key" (a stable identity such as a memory address),
    "id", "name" and "params". An entry whose parameters change in place (Blender's
    "Adjust Last Operation" panel) counts as new, so the adjustment is recorded.
    """

    def __init__(self):
        self._seen = set()

    @staticmethod
    def _fingerprint(entry):
        # Strict plain values only: anything else becomes its type name, so fingerprinting never calls
        # str() or iteration on an object it was handed (no stringifying fallback).
        params = json.dumps(_plain(entry.get("params") or {}), sort_keys=True)
        return (entry.get("key"), entry.get("id"), params)

    def reset(self, entries=()):
        self._seen = {self._fingerprint(e) for e in entries or ()}

    def new_entries(self, entries):
        live, new = set(), []
        for entry in entries or ():
            fingerprint = self._fingerprint(entry)
            live.add(fingerprint)
            if fingerprint not in self._seen:
                new.append(entry)
        self._seen = live
        return new
