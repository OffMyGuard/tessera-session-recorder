"""Replay planning, operator classification, parameter checks and the replay report.

No Blender import: this is the part of replay that can be tested and run
anywhere. ``replay_blender`` executes a plan inside Blender, and the command
line (``python -m tessera_recorder replay``) starts a background Blender to do
it. ``--dry-run`` uses only this module.

A replay walks the recorded events in order (one report row per event):

* ``operator`` events are run again with their recorded parameters, after
  restoring the recorded mode, active object, selection and Edit Mode
  selection, when the operator is safe and meaningful to replay; otherwise the
  row is ``skipped`` with the operator class and the reason;
* scene events (object added, transform, mesh, modifiers, selection, mode...)
  are checked against the replayed scene: ``verified`` when the replay already
  matches the recorded result, ``applied`` when the replay still shows the
  recorded "before" state (the change came from a script property write, which
  Blender's operation history never shows), and ``diverged`` (then corrected
  from the recording, ``resynced``) when it shows something else;
* at each ``snapshot`` event the replayed scene digest is compared with the
  recorded one (same digest code as the recorder);
* everything else (session markers, notes, agent step boundaries) is ``ok``.

The report is JSON Lines, one row per event, then one summary row.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import schema
from .blender_scene import geometry_digest
from .reader import iter_events, loads_strict, read_meta
from .redact import safe_params, scrub
from .validate import validate_session
from .writer import UnsafePathError, check_contained

REPORT_FORMAT = "tessera-replay-report"
REPORT_VERSION = 1
OK, DIVERGED, SKIPPED, PLANNED = "ok", "diverged", "skipped", "planned"
MAX_INT_PARAM = 1000          # larger whole-number parameters (cuts, segments...) are not replayed
MAX_REPLAY_VERTICES = 250000  # the replay stops when the scene grows past this many mesh vertices

MARKER_TYPES = frozenset({"session_start", "session_pause", "session_resume", "session_stop", "note",
                          "file_saved", "agent_step_start", "agent_step_end", "recorder_error"})
STATE_TYPES = frozenset({"object_added", "object_removed", "object_renamed", "parent_changed",
                         "transform_changed", "mesh_changed", "materials_changed", "modifiers_changed",
                         "selection_changed", "mode_changed", "edit_selection_changed"})
HISTORY_TYPES = frozenset({"undo", "redo"})

_SNAPSHOT_FILE = re.compile(r"^snapshots/\d{4,}\.json$")
_GEOMETRY_FILE = re.compile(r"^geometry/([0-9a-f]{16})\.json$")


class ReplayRefused(Exception):
    """The session cannot be replayed (it does not validate, or a file is unsafe). The message is for the user."""


class ReplayPostMutationError(ReplayRefused):
    """A refusal or failure occurred after the replay already modified the scene."""


class ReplayReportError(ReplayPostMutationError):
    """Writing the replay report failed after the replay already modified the scene."""


# ------------------------------------------------------------------- session

class Session:
    """A validated session folder, with its events and lazy access to snapshot and geometry files."""

    def __init__(self, path, meta, events, warnings=()):
        self.path = Path(path)
        self.meta = meta
        self.events = events
        self.warnings = list(warnings)
        self._files = {}

    @classmethod
    def load(cls, session_dir, require_valid=True):
        path = Path(session_dir)
        if not path.is_dir():
            raise ReplayRefused("not a session folder: %s" % path)
        warnings = []
        if require_valid:
            report = validate_session(path)
            if not report.ok:
                raise ReplayRefused("the session does not validate, so it is not replayed: "
                                    + "; ".join(report.errors[:5]))
            warnings = report.warnings
        try:
            meta = read_meta(path)
            events = list(iter_events(path, strict=True))
        except (OSError, ValueError) as exc:
            raise ReplayRefused("the session cannot be read (%s)" % type(exc).__name__) from exc
        return cls(path, meta, events, warnings)

    @property
    def name(self):
        return self.path.name

    @property
    def format_version(self):
        return self.meta.get("format_version")

    @property
    def geometry_cap(self):
        cap = (self.meta.get("options") or {}).get("geometry_cap")
        return cap if isinstance(cap, int) and not isinstance(cap, bool) and cap >= 0 else 20000

    def _read(self, rel, pattern):
        if not isinstance(rel, str) or not pattern.match(rel):
            raise ReplayRefused("unexpected file reference %r" % (rel,))
        if rel in self._files:
            return self._files[rel]
        target = self.path / rel
        try:
            check_contained(self.path, target)
            document = loads_strict(target.read_bytes().decode("utf-8"))
        except (UnsafePathError, OSError, UnicodeDecodeError, ValueError) as exc:
            raise ReplayRefused("%s cannot be read (%s)" % (rel, type(exc).__name__)) from exc
        if not isinstance(document, dict) or document.get("session_id") != self.meta.get("session_id"):
            raise ReplayRefused("%s does not belong to this session" % rel)
        self._files[rel] = document
        return document

    def snapshot(self, rel):
        return self._read(rel, _SNAPSHOT_FILE)

    def geometry(self, rel):
        """The geometry document at rel, checked against the digest in its name."""
        document = self._read(rel, _GEOMETRY_FILE)
        expected = _GEOMETRY_FILE.match(rel).group(1)
        try:
            actual = geometry_digest(document)
        except ValueError as exc:
            raise ReplayRefused("%s is malformed (%s)" % (rel, exc)) from exc
        if actual != expected:
            raise ReplayRefused("%s does not match its digest" % rel)
        return document


# ------------------------------------------------------- operator classes

# The replay runs only operators on this reviewed list, by exact id. A recording
# is data: it can name any operator, including ones another installed add-on
# registered, so a module prefix ("object.") is not enough. Every entry below is
# a built-in Blender modelling operator that only edits the selected objects of
# the scene it runs in; none opens, saves or links files, runs scripts, links
# other data blocks into the scene or needs the mouse position. Their growth
# parameters are capped (OPERATOR_LIMITS) and the replay estimates their growth
# before they run (replay_blender).
REVIEWED_OPERATORS = frozenset({
    # objects
    "object.editmode_toggle", "object.mode_set", "object.select_all", "object.delete", "object.duplicate",
    "object.duplicate_move", "object.join", "object.parent_set", "object.parent_clear", "object.transform_apply",
    "object.origin_set", "object.location_clear", "object.rotation_clear", "object.scale_clear",
    "object.shade_smooth", "object.shade_flat", "object.shade_auto_smooth", "object.modifier_add",
    "object.modifier_remove", "object.modifier_apply", "object.modifier_move_up", "object.modifier_move_down",
    "object.modifier_move_to_index", "object.material_slot_add", "object.material_slot_remove",
    "object.material_slot_assign", "object.empty_add", "object.hide_view_set", "object.hide_view_clear",
    # mesh primitives
    "mesh.primitive_cube_add", "mesh.primitive_plane_add", "mesh.primitive_circle_add",
    "mesh.primitive_uv_sphere_add", "mesh.primitive_ico_sphere_add", "mesh.primitive_cylinder_add",
    "mesh.primitive_cone_add", "mesh.primitive_torus_add", "mesh.primitive_grid_add", "mesh.primitive_monkey_add",
    # Edit Mode
    "mesh.select_all", "mesh.select_mode", "mesh.select_more", "mesh.select_less", "mesh.select_linked",
    "mesh.extrude_region_move", "mesh.extrude_region_shrink_fatten", "mesh.extrude_context_move",
    "mesh.extrude_faces_move", "mesh.extrude_edges_move", "mesh.extrude_vertices_move", "mesh.extrude_region",
    "mesh.extrude_context", "mesh.inset", "mesh.bevel", "mesh.subdivide", "mesh.unsubdivide", "mesh.delete",
    "mesh.dissolve_verts", "mesh.dissolve_edges", "mesh.dissolve_faces", "mesh.dissolve_limited", "mesh.merge",
    "mesh.remove_doubles", "mesh.fill", "mesh.fill_grid", "mesh.edge_face_add", "mesh.flip_normals",
    "mesh.normals_make_consistent", "mesh.faces_shade_smooth", "mesh.faces_shade_flat", "mesh.mark_seam",
    "mesh.mark_sharp", "mesh.duplicate", "mesh.duplicate_move", "mesh.bridge_edge_loops", "mesh.poke",
    "mesh.quads_convert_to_tris", "mesh.tris_convert_to_quads", "mesh.symmetrize", "mesh.solidify",
    "mesh.vertices_smooth", "mesh.edge_split", "mesh.split", "mesh.separate", "mesh.spin",
    # transforms
    "transform.translate", "transform.rotate", "transform.resize", "transform.shrink_fatten",
    "transform.push_pull", "transform.shear", "transform.tosphere", "transform.mirror", "transform.edge_slide",
    "transform.vert_slide", "transform.transform",
    # materials and UVs
    "material.new", "uv.smart_project", "uv.unwrap", "uv.cube_project", "uv.cylinder_project",
    "uv.sphere_project", "uv.reset",
})

# Whole-number parameters that make geometry grow: the replay refuses larger values before running
# anything. Any other whole-number parameter is capped at MAX_INT_PARAM.
OPERATOR_LIMITS = {
    "number_cuts": 16, "segments": 64, "ring_count": 64, "subdivisions": 6, "x_subdivisions": 256,
    "y_subdivisions": 256, "vertices": 256, "major_segments": 128, "minor_segments": 64, "steps": 64,
    "iterations": 16, "repeat": 16, "levels": 4, "render_levels": 4, "count": 64,
}
OPERATOR_MINS = {
    ("mesh.primitive_uv_sphere_add", "segments"): 3,
    ("mesh.primitive_uv_sphere_add", "ring_count"): 3,
    ("mesh.primitive_ico_sphere_add", "subdivisions"): 1,
    ("mesh.primitive_grid_add", "x_subdivisions"): 2,
    ("mesh.primitive_grid_add", "y_subdivisions"): 2,
    ("mesh.primitive_cylinder_add", "vertices"): 3,
    ("mesh.primitive_cone_add", "vertices"): 3,
    ("mesh.primitive_circle_add", "vertices"): 3,
    ("mesh.primitive_torus_add", "major_segments"): 3,
    ("mesh.primitive_torus_add", "minor_segments"): 3,
    ("mesh.spin", "steps"): 1,
    ("mesh.subdivide", "number_cuts"): 1,
    ("mesh.bevel", "segments"): 1,
    ("mesh.fill_grid", "span"): 1,
}
# Parameters that would make the replayed object share its data with another object.
_LINKING_PARAMS = ("linked",)

# Modifier types the replay may create, and the settings it may give them.
REVIEWED_MODIFIERS = frozenset({
    "SUBSURF", "MIRROR", "BEVEL", "SOLIDIFY", "ARRAY", "TRIANGULATE", "WEIGHTED_NORMAL", "DECIMATE",
    "EDGE_SPLIT", "SMOOTH", "LAPLACIANSMOOTH", "CORRECTIVE_SMOOTH", "WELD", "WIREFRAME", "SIMPLE_DEFORM",
    "CAST", "SCREW", "SHRINKWRAP", "CURVE", "LATTICE",
})
MODIFIER_LIMITS = {"levels": 4, "render_levels": 4, "quality": 6, "count": 64, "segments": 32, "steps": 64,
                   "render_steps": 64, "iterations": 32, "repeat": 32, "resolution": 64}
_MODIFIER_REFUSED_WORDS = ("path", "file", "cache", "directory", "script", "node", "texture", "image")


_NON_GROWING_MODIFIERS = frozenset({
    "WEIGHTED_NORMAL", "DECIMATE", "SMOOTH", "LAPLACIANSMOOTH", "CORRECTIVE_SMOOTH",
    "WELD", "SIMPLE_DEFORM", "CAST", "SHRINKWRAP", "CURVE", "LATTICE",
})


def _named_ints(value, prefix=""):
    """(parameter name, whole number) pairs found anywhere in a parameter dictionary."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, bool):
                continue
            if isinstance(item, int):
                yield str(key), item
            elif isinstance(item, (dict, list)):
                yield from _named_ints(item, str(key))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, int) and not isinstance(item, bool):
                yield prefix, item
            elif isinstance(item, (dict, list)):
                yield from _named_ints(item, prefix)


def _any_true(value, keys):
    if isinstance(value, dict):
        return any((k in keys and bool(v)) or _any_true(v, keys) for k, v in value.items())
    if isinstance(value, list):
        return any(_any_true(v, keys) for v in value)
    return False


def operator_problem(op_id, params):
    """Why the replay refuses to run this reviewed operator with these parameters, or None.

    Checked before the operator runs: growth parameters above OPERATOR_LIMITS,
    linked duplicates, and modifiers that are not on the reviewed list.
    """
    params = params if isinstance(params, dict) else {}
    for name, number in _named_ints(params):
        limit = OPERATOR_LIMITS.get(name)
        if limit is not None:
            if number < 0:
                return "%s %d must not be negative" % (name, number)
            if abs(number) > limit:
                return "%s %d is above the replay limit of %d" % (name, number, limit)
        min_val = OPERATOR_MINS.get((op_id, name))
        if min_val is not None and number < min_val:
            return "%s %d is below the minimum valid value of %d for %s" % (name, number, min_val, op_id)
    if _any_true(params, _LINKING_PARAMS):
        return "a linked duplicate shares its data with the original, so it is not replayed"
    if op_id == "object.modifier_add" and params.get("type", "SUBSURF") not in REVIEWED_MODIFIERS:
        return "modifier type %s is not on the replay's reviewed list" % (params.get("type"),)
    return None


def estimate_modifier_vertices(base_verts, specs, limit=MAX_REPLAY_VERTICES,
                               base_corners=None, base_edges=None, base_faces=None):
    """Conservative cumulative evaluated-geometry estimate across an object's modifier stack.

    Propagates exact/conservative ``(vertices, edges, faces, corners)`` topology
    through each modifier in ``specs`` so chained combinations such as
    ``TRIANGULATE -> EDGE_SPLIT -> ARRAY`` and arbitrary-genus ``SUBSURF``
    cannot undercount evaluated vertices.
    """
    v = max(int(base_verts or 0), 0)
    e = None if base_edges is None else max(int(base_edges), 0)
    f = None if base_faces is None else max(int(base_faces), 0)
    c = None if base_corners is None else max(int(base_corners), 0)
    spec_list = [s for s in (specs or ()) if isinstance(s, dict)]
    if not spec_list:
        return v, (
            ("base mesh has %d vertices, above the replay limit of %d" % (v, limit))
            if v > limit else None
        )
    v = max(v, 1)

    def _scale_all(k):
        nonlocal v, e, f, c
        v *= k
        if e is not None:
            e *= k
        if f is not None:
            f *= k
        if c is not None:
            c *= k

    def _strict_int(settings, key, default, mod_name):
        if key not in settings or settings[key] is None:
            return default, None
        val = settings[key]
        if isinstance(val, bool) or not isinstance(val, int):
            return None, "modifier %s setting %s must be an integer, not %s" % (mod_name, key, type(val).__name__)
        return val, None

    topo_exact = True
    for spec in spec_list:
        mtype = spec.get("type")
        mname = spec.get("name", "")
        settings = spec.get("settings") if isinstance(spec.get("settings"), dict) else {}
        if mtype == "SUBSURF":
            l1, err = _strict_int(settings, "levels", 1, mname)
            if err:
                return v, err
            l2, err = _strict_int(settings, "render_levels", 2, mname)
            if err:
                return v, err
            lvl = max(l1, l2, 1)
            if e is not None and f is not None and c is not None and (e > 0 or f > 0 or c > 0):
                for _ in range(min(lvl, 10)):
                    v, e, f, c = v + e + f, 2 * e + c, c, 4 * c
                    if v > limit:
                        return v, ("cumulative modifier stack (up to %s %s) would evaluate to ~%d vertices, "
                                   "above the replay limit of %d") % (mtype, mname, v, limit)
            else:
                _scale_all(6 * (4 ** min(lvl - 1, 9)))
                topo_exact = False
        elif mtype == "TRIANGULATE" or (
            mtype == "DECIMATE"
            and settings.get("decimate_type") in (None, "COLLAPSE")
            and bool(settings.get("use_collapse_triangulate"))
        ):
            if f is not None and c is not None:
                if topo_exact:
                    new_tris = max(f, c - 2 * f)
                    new_c = max(c, 3 * new_tris)
                    if e is not None:
                        e = e + max(0, new_tris - f)
                    f = new_tris
                    c = new_c
                else:
                    # After approximate topology modifiers, never subtract independently inflated bounds.
                    new_tris = max(2 * f, c)
                    if e is not None:
                        e = e + new_tris
                    f = new_tris
                    c = max(c, 3 * new_tris)
        elif mtype == "ARRAY":
            fit_type = settings.get("fit_type")
            if fit_type not in (None, "FIXED_COUNT"):
                return v, "ARRAY modifier %s uses unbounded fit_type %r" % (mname, fit_type)
            if settings.get("start_cap") or settings.get("end_cap"):
                return v, ("ARRAY modifier %s references cap object(s) (start_cap/end_cap) whose evaluated "
                           "geometry cannot be bounded without dependency expansion; refused by replay budget") % (
                    mname,)
            cnt, err = _strict_int(settings, "count", 2, mname)
            if err:
                return v, err
            _scale_all(max(1, cnt))
        elif mtype == "MIRROR":
            axes = settings.get("use_axis")
            if isinstance(axes, (list, tuple)) and len(axes) >= 1:
                axis_flags = [bool(a) for a in axes[:3]]
            else:
                axis_flags = [True, False, False]
            bisect = settings.get("use_bisect_axis")
            if isinstance(bisect, (list, tuple)):
                bisect_flags = [bool(b) for b in bisect[:3]] + [False] * max(0, 3 - len(bisect))
            else:
                bisect_flags = [False, False, False]
            if not any(axis_flags):
                axis_flags = [True]
            for idx_a, enabled in enumerate(axis_flags):
                if not enabled:
                    continue
                if idx_a < len(bisect_flags) and bisect_flags[idx_a]:
                    if e is None:
                        return v, "MIRROR modifier %s with use_bisect_axis requires edge topology to bound evaluated geometry" % (
                            mname,)
                    orig_e = e
                    v = v + orig_e
                    e = 2 * orig_e
                    if f is not None:
                        f = f + orig_e
                    if c is not None:
                        c = c + 4 * orig_e
                _scale_all(2)
                if v > limit:
                    return v, ("cumulative modifier stack (up to %s %s) would evaluate to ~%d vertices, "
                               "above the replay limit of %d") % (mtype, mname, v, limit)
        elif mtype == "SOLIDIFY":
            smode = settings.get("solidify_mode")
            if smode not in (None, "EXTRUDE"):
                return v, ("SOLIDIFY modifier %s uses complex solidify_mode %r whose non-manifold vertex "
                           "splitting cannot be bounded by 2*V; refused by replay budget") % (mname, smode)
            orig_e = e
            orig_v = v
            v *= 2
            if orig_e is not None:
                e = 2 * orig_e + orig_v
                if f is not None:
                    f = 2 * f + orig_e
                if c is not None:
                    c = 2 * c + 4 * orig_e
            else:
                if f is not None:
                    f *= 2
                if c is not None:
                    c = 2 * c + 4 * orig_v
                topo_exact = False
        elif mtype == "BEVEL":
            if e is None or c is None:
                return v, "BEVEL modifier %s requires edge/corner topology to bound evaluated geometry" % (mname,)
            segs_raw, err = _strict_int(settings, "segments", 1, mname)
            if err:
                return v, err
            segs = max(1, segs_raw)
            # Blender bmesh_bevel replaces each vertex of degree d with boundary/miter/vmesh
            # vertices; summing degree d over all vertices gives 2*E, conservatively bounded by
            # (2*E + C) * (segs + 1)^2 (covers octahedron/high-valence sharp & arc miters).
            v = max(v * (2 * segs + 1), (2 * e + c) * ((segs + 1) ** 2))
            e = max(e * (2 * segs + 1), 3 * v)
            f = max((f or 0) * (2 * segs + 1), 2 * v)
            c = max(c * (2 * segs + 1), 6 * v)
            topo_exact = False
        elif mtype == "SCREW":
            st1, err = _strict_int(settings, "steps", 16, mname)
            if err:
                return v, err
            st2, err = _strict_int(settings, "render_steps", 16, mname)
            if err:
                return v, err
            it1, err = _strict_int(settings, "iterations", 1, mname)
            if err:
                return v, err
            steps = max(1, st1, st2)
            iters = max(1, it1)
            k = steps * iters
            orig_v = v
            orig_e = e
            v = orig_v * (k + 1)
            if orig_e is not None:
                e = orig_e * (k + 1) + orig_v * k
                if f is not None:
                    f = f * k + orig_e * k
                if c is not None:
                    c = c * k + 4 * orig_e * k
            else:
                if f is not None:
                    f = f * k + orig_v * k
                if c is not None:
                    c = c * k + 4 * orig_v * k
                topo_exact = False
        elif mtype == "WIREFRAME":
            # Blender bmesh_wireframe creates 2*V + C verts, 2*C quads (4*C edges, 8*C corners),
            # plus when use_boundary is enabled (default True) additional boundary verts & 2 quads/boundary edge
            # (conservatively bounded by all E edges), plus original geometry when use_replace is False.
            use_replace = settings.get("use_replace", True)
            use_boundary = settings.get("use_boundary", True)
            if c is not None and e is not None and f is not None:
                orig_v, orig_e, orig_f, orig_c = v, e, f, c
                b_e = orig_e if use_boundary else 0
                v = 2 * orig_v + orig_c + b_e + (0 if use_replace else orig_v)
                e = 4 * orig_c + 4 * b_e + (0 if use_replace else orig_e)
                f = 2 * orig_c + 2 * b_e + (0 if use_replace else orig_f)
                c = 8 * orig_c + 8 * b_e + (0 if use_replace else orig_c)
            else:
                _scale_all(8 if use_boundary else (6 if not use_replace else 5))
                if e is not None:
                    e = max(e, 3 * v)
                if f is not None:
                    f = max(f, 2 * v)
                if c is not None:
                    c = max(c, 6 * v)
                topo_exact = False
        elif mtype == "SKIN":
            return v, ("SKIN modifier %s performs adaptive per-edge subdivision (up to 128 vertices/edge) "
                       "whose geometry cannot be bounded without skin-radius data; refused by replay budget") % (mname,)
        elif mtype == "EDGE_SPLIT":
            if c is None:
                return v, "EDGE_SPLIT modifier %s requires face-corner topology to bound evaluated geometry" % (
                    spec.get("name", ""),)
            v = v + c
            if e is not None:
                e = e + c
        elif mtype == "BOOLEAN":
            return v, ("BOOLEAN modifier %s cannot be safely geometry-bounded (depends on operand topology and "
                       "arbitrary face-pair intersections); refused by replay budget") % (mname,)
        elif mtype in _NON_GROWING_MODIFIERS:
            pass  # explicitly reviewed non-growing modifier
        else:
            return v, ("modifier %s (type %s) cannot be safely geometry-bounded; refused by replay budget"
                       % (mname, mtype))
        if v > limit:
            return v, ("cumulative modifier stack (up to %s %s) would evaluate to ~%d vertices, "
                       "above the replay limit of %d") % (mtype, spec.get("name", ""), v, limit)
    return v, None


def modifier_stack_problem(base_verts, specs, limit=MAX_REPLAY_VERTICES,
                           base_corners=None, base_edges=None, base_faces=None):
    """Conservative cumulative evaluated-geometry bound across an object's modifier stack.

    Returns a reason string when the cumulative evaluated vertex estimate exceeds
    ``limit``, or None when it stays within budget.
    """
    _est, problem = estimate_modifier_vertices(
        base_verts, specs, limit=limit,
        base_corners=base_corners, base_edges=base_edges, base_faces=base_faces,
    )
    return problem


def modifier_problem(spec):
    """Why a recorded modifier (name, type, settings) is not rebuilt by the replay, or None.

    Only reviewed modifier types are created; settings that name files, caches,
    scripts, node groups, textures or images are refused, text settings must not
    look like paths, object references must be {"object": name}, and settings
    that make geometry grow are capped (MODIFIER_LIMITS).
    """
    if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
        return "malformed modifier"
    if spec.get("type") not in REVIEWED_MODIFIERS:
        return "modifier type %s is not on the replay's reviewed list" % (spec.get("type"),)
    settings = spec.get("settings") or {}
    if not isinstance(settings, dict):
        return "modifier %s has malformed settings" % spec["name"]
    if spec.get("type") == "ARRAY" and "fit_type" in settings and settings.get("fit_type") not in (None, "FIXED_COUNT"):
        return "ARRAY modifier %s uses unbounded fit_type %r" % (spec["name"], settings.get("fit_type"))
    if spec.get("type") == "ARRAY" and (settings.get("start_cap") or settings.get("end_cap")):
        return "ARRAY modifier %s references cap object(s) (start_cap/end_cap) that cannot be bounded safely" % (
            spec["name"],)
    if spec.get("type") == "SOLIDIFY" and "solidify_mode" in settings and settings.get("solidify_mode") not in (None, "EXTRUDE"):
        return "SOLIDIFY modifier %s uses complex solidify_mode %r that cannot be bounded safely" % (
            spec["name"], settings.get("solidify_mode"))
    for key, value in settings.items():
        lowered = str(key).lower()
        if any(word in lowered for word in _MODIFIER_REFUSED_WORDS):
            return "modifier setting %s is not replayed (it can name a file or other data)" % key
        if isinstance(value, str) and re.search(r"[\\/:]", value):
            return "modifier setting %s looks like a path" % key
        if isinstance(value, dict) and (set(value) != {"object"} or not isinstance(value["object"], str)):
            return "modifier setting %s is not a plain value or an object name" % key
        if key in MODIFIER_LIMITS or key == "octree_depth":
            if isinstance(value, bool) or not isinstance(value, int):
                return "modifier setting %s must be an integer, not %s" % (key, type(value).__name__)
        if isinstance(value, int) and not isinstance(value, bool):
            limit = MODIFIER_LIMITS.get(key)
            if limit is not None and abs(value) > limit:
                return "modifier setting %s %d is above the replay limit of %d" % (key, value, limit)
    return None


_FILE_MODULES = frozenset({"wm", "file", "preferences", "script", "sound", "image", "buttons", "extensions",
                           "import_scene", "import_mesh", "import_curve", "import_image", "import_anim",
                           "export_scene", "export_mesh", "export_anim", "cachefile", "render", "ed"})
_UI_MODULES = frozenset({"screen", "ui", "view2d", "view3d", "console", "info", "text", "outliner",
                         "spreadsheet", "node", "graph", "action", "nla", "clip", "sequencer", "dopesheet",
                         "time", "anim", "workspace", "asset", "marker", "palette", "font"})
_STROKE_MODULES = frozenset({"sculpt", "paint", "gpencil", "grease_pencil", "sculpt_curves", "curves"})
_UI_WM = ("tool_set", "context_", "call_", "search", "toolbar", "doc_", "operator_", "drop", "redraw",
          "splash", "properties_")
_MOUSE_NAMES = frozenset({"select", "select_pick", "select_box", "select_circle", "select_lasso",
                          "select_linked_pick", "shortest_path_pick", "loop_select", "edgering_select",
                          "knife_tool", "polybuild_face_at_cursor_move", "polybuild_split_at_cursor_move",
                          "polybuild_dissolve_at_cursor", "polybuild_extrude_at_cursor_move"})
_UNSAFE_WORDS = ("bake", "export", "import", "file", "save", "open", "script", "quick_", "ocean", "fluid",
                 "cache", "render", "_run", "link_append", "make_local")

CLASS_REASONS = {
    "history": "undo and redo are replayed through the scene changes recorded after them",
    "file_or_dialog": "window-manager, file, dialog and preference operations are never replayed",
    "view_or_ui": "view, editor and interface operations change nothing the recording tracks",
    "mouse_selection": "selection made with the mouse; its result is applied from the recorded selection",
    "brush_stroke": "brush strokes are not recorded; the result is applied from the recorded mesh geometry",
    "unsafe": "may write files or start long simulations, so it is never replayed",
    "not_allowlisted": "this operator is not on the replay's reviewed list of modelling operators",
    "invalid": "the recorded operator id is not a valid Blender operator name",
}


def classify_operator(op_id):
    """(replayable, operator class, reason). Replayable operators have class "replayable"."""
    text = str(op_id or "")
    if not re.match(r"^[a-z0-9_]+\.[a-z0-9_]+$", text):
        return False, "invalid", CLASS_REASONS["invalid"]
    module, _, name = text.partition(".")
    if module == "ed":
        return False, "history", CLASS_REASONS["history"]
    if module == "wm" and name.startswith(_UI_WM):
        return False, "view_or_ui", CLASS_REASONS["view_or_ui"]
    if module in _FILE_MODULES or module.startswith(("import_", "export_")):
        return False, "file_or_dialog", CLASS_REASONS["file_or_dialog"]
    if name in _MOUSE_NAMES or name.endswith(("_pick", "_box", "_circle", "_lasso")):
        return False, "mouse_selection", CLASS_REASONS["mouse_selection"]
    if module in _STROKE_MODULES or name.endswith("_stroke"):
        return False, "brush_stroke", CLASS_REASONS["brush_stroke"]
    if module in _UI_MODULES:
        return False, "view_or_ui", CLASS_REASONS["view_or_ui"]
    if any(word in name for word in _UNSAFE_WORDS):
        return False, "unsafe", CLASS_REASONS["unsafe"]
    if text not in REVIEWED_OPERATORS:
        return False, "not_allowlisted", CLASS_REASONS["not_allowlisted"]
    return True, "replayable", ""


def _whole_numbers(value):
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _whole_numbers(item)
    elif isinstance(value, list):
        for item in value:
            yield from _whole_numbers(item)


def sanitize_params(params, max_int=MAX_INT_PARAM):
    """(parameters to pass, problem or None). The recording filter is applied again on replay."""
    clean = safe_params(params if isinstance(params, dict) else {})
    for number in _whole_numbers(clean):
        if abs(number) > max_int:
            return clean, "a whole-number parameter (%d) is above the replay limit of %d" % (number, max_int)
    return clean, None


# ---------------------------------------------------------------------- plan

@dataclass
class Plan:
    steps: list = field(default_factory=list)
    start: dict = None
    last_seq: int = -1
    until_step: int = None


def _step_kind(etype):
    if etype == "snapshot":
        return "snapshot"
    if etype == "operator":
        return "operator"
    if etype in STATE_TYPES:
        return "state"
    if etype in HISTORY_TYPES:
        return "history"
    if etype in MARKER_TYPES or str(etype).startswith(schema.CUSTOM_TYPE_PREFIX):
        return "marker"
    return "unknown"


def plan(events, until_step=None):
    """Steps to replay, in recorded order, up to and including the event with seq == until_step.

    The first snapshot is the start state. An operator restores the recorded
    context only when the event before it is not another operator: operators
    noticed in the same check share one observed context, so only the first of
    them gets it, and the rest run where the previous ones left the scene.
    """
    result = Plan(until_step=until_step)
    previous_kind = None
    last_non_state = None
    last_edit = {}
    for event in events:
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            continue
        if until_step is not None and seq > until_step:
            break
        etype = str(event.get("type"))
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        kind = _step_kind(etype)
        step = {"seq": seq, "type": etype, "kind": kind, "actor": event.get("actor"), "agent": event.get("agent"),
                "attribution": event.get("attribution"), "agent_step": event.get("step"), "data": data}
        if kind == "snapshot" and result.start is None:
            step["start"] = True
            result.start = step
        elif kind == "operator":
            replayable, op_class, reason = classify_operator(data.get("id"))
            step["op_class"] = op_class
            step["apply_context"] = previous_kind != "operator"
            if not replayable:
                step["skip"] = {"class": op_class, "reason": reason}
        elif etype == "edit_selection_changed":
            step["previous_edit"] = last_edit.get(data.get("object"))
            last_edit[data.get("object")] = data
        if kind == "state":
            # Scene changes noticed right after operations may combine their result with later edits.
            step["after_operator"] = last_non_state == "operator"
        else:
            last_non_state = kind
        result.steps.append(step)
        result.last_seq = seq
        previous_kind = kind
    return result


# -------------------------------------------------------------------- report

def row_for(step, status, action, **extra):
    row = {"seq": step["seq"], "type": step["type"], "actor": step.get("actor"), "status": status,
           "action": action}
    for key in ("agent", "attribution", "agent_step"):
        if step.get(key) is not None:
            row[key] = step[key]
    if step["type"] == "operator":
        row["op"] = step["data"].get("id")
    row.update({k: v for k, v in extra.items() if v is not None})
    return row


def summarize(rows, **extra):
    counts = Counter(row["status"] for row in rows)
    snapshots = [row for row in rows if isinstance(row.get("snapshot"), dict)]
    matched = sum(1 for row in snapshots if row["snapshot"].get("matched"))
    first = next((row for row in rows if row["status"] == DIVERGED), None)
    skipped = Counter(row.get("skip_class") or "other" for row in rows if row["status"] == SKIPPED)
    aborted = extra.get("aborted")
    if counts.get(PLANNED):
        result = "planned"
    elif not aborted and not counts.get(DIVERGED) and snapshots and matched == len(snapshots):
        result = "matched"
    else:
        result = "diverged"
    summary = {
        "summary": True,
        "format": REPORT_FORMAT,
        "report_version": REPORT_VERSION,
        "steps": len(rows),
        "ok": counts.get(OK, 0),
        "diverged": counts.get(DIVERGED, 0),
        "skipped": counts.get(SKIPPED, 0),
        "planned": counts.get(PLANNED, 0),
        "operators_executed": sum(1 for row in rows if row["type"] == "operator" and row["action"] == "executed"),
        "snapshots_checked": len(snapshots),
        "snapshots_matched": matched,
        "first_divergence": ({"seq": first["seq"], "type": first["type"], "reason": first.get("reason")}
                             if first is not None else None),
        "skipped_by_class": dict(sorted(skipped.items())),
        "by_actor": dict(sorted(Counter(str(row.get("actor")) for row in rows).items())),
        "agents": dict(sorted(Counter(row["agent"] for row in rows if row.get("agent")).items())),
        "result": result,
    }
    summary.update({k: v for k, v in extra.items() if v is not None})
    return summary


def _inside(path, folder):
    try:
        Path(path).resolve().relative_to(Path(folder).resolve())
        return True
    except ValueError:
        return False


def preflight_report_path(path, session_dir=None, overwrite=True):
    """Validate report destination before mutating any scene. Returns Path.

    Uses an exclusively created random temporary file (``tempfile.mkstemp``) to
    probe directory writability so pre-existing files or symlinks are never
    truncated or unlinked.
    """
    path = Path(path)
    if session_dir is not None and _inside(path, session_dir):
        raise ReplayRefused("the replay report must not be written inside the session folder "
                            "(that would add a file to a finished recording)")
    if path.is_symlink():
        raise ReplayRefused("the replay report destination must not be a symlink: %s" % path)
    if path.exists():
        if path.is_dir():
            raise ReplayRefused("the replay report destination is a directory: %s" % path)
        if not overwrite:
            raise ReplayRefused("the replay report already exists and overwrite is disabled: %s" % path)
        if not path.is_file():
            raise ReplayRefused("the replay report destination is not a regular file: %s" % path)
        try:
            mode = path.stat().st_mode
        except OSError as exc:
            raise ReplayRefused("cannot inspect replay report destination %s: %s" % (path, exc)) from exc
        if (mode & 0o200) == 0 or not os.access(str(path), os.W_OK):
            raise ReplayRefused("the replay report destination is not writable: %s" % path)
    parent = path.parent
    if parent.is_symlink():
        raise ReplayRefused("the replay report folder must not be a symlink: %s" % parent)
    try:
        parent.mkdir(parents=True, exist_ok=True)
        if not parent.is_dir():
            raise ReplayRefused("the replay report folder is not a directory: %s" % parent)
        fd, probe_name = tempfile.mkstemp(prefix=".tessera_probe_", suffix=".tmp", dir=str(parent))
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(probe_name)
            except OSError:
                pass
    except ReplayRefused:
        raise
    except OSError as exc:
        raise ReplayRefused("cannot write replay report to %s: %s" % (path, exc))
    return path


def write_report(path, rows, summary, session_dir=None, overwrite=True):
    """Write the report as JSON Lines (rows, then the summary) atomically. Never inside the session folder."""
    path = preflight_report_path(path, session_dir=session_dir, overwrite=overwrite)
    lines = [json.dumps(scrub(row), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
             for row in list(rows) + [summary]]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".tessera_report_", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        if not overwrite:
            try:
                os.link(tmp_name, str(path))
            except FileExistsError as exc:
                raise ReplayRefused("the replay report already exists and overwrite is disabled: %s" % path) from exc
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            tmp_name = None
        else:
            os.replace(tmp_name, path)
            tmp_name = None
    except ReplayRefused:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise
    except OSError as exc:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise ReplayRefused("cannot write replay report to %s: %s" % (path, exc))
    return path


def read_report(path):
    """(rows, summary) from a report file."""
    rows, summary = [], None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = loads_strict(line)
        if isinstance(item, dict) and item.get("summary") is True:
            summary = item
        elif isinstance(item, dict):
            rows.append(item)
    return rows, summary


def dry_run(session, until_step=None):
    """(rows, summary) of what a replay would do, without Blender."""
    result = plan(session.events, until_step)
    rows = []
    for step in result.steps:
        if step.get("skip"):
            rows.append(row_for(step, SKIPPED, "skip", reason=step["skip"]["reason"],
                                skip_class=step["skip"]["class"]))
            continue
        if step["kind"] == "operator":
            params, problem = sanitize_params(step["data"].get("params"))
            problem = problem or operator_problem(step["data"].get("id"), params)
            if problem:
                rows.append(row_for(step, SKIPPED, "skip", reason=problem, skip_class="parameter_limit"))
                continue
        if step["kind"] == "unknown":
            rows.append(row_for(step, SKIPPED, "skip", reason="unknown event type", skip_class="unknown_event"))
            continue
        action = {"operator": "execute", "state": "check_or_apply", "snapshot": "compare",
                  "history": "noop", "marker": "noop"}[step["kind"]]
        if step.get("start"):
            action = "rebuild_start"
        rows.append(row_for(step, PLANNED, action))
    summary = summarize(rows, session=session.name, format_version=session.format_version,
                        until_step=until_step, last_seq=result.last_seq,
                        start_seq=result.start["seq"] if result.start else None)
    return rows, summary


# ------------------------------------------------------------ step labels

_NAME_CHARS = 40
_LABEL_CHARS = 72
_EVENT_WORDS = {
    "session_start": "Session start", "session_stop": "Session end", "session_pause": "Recording paused",
    "session_resume": "Recording resumed", "snapshot": "Snapshot", "undo": "Undo", "redo": "Redo",
    "file_saved": "File saved", "note": "Note", "recorder_error": "Recorder problem",
    "object_added": "Add %s", "object_removed": "Delete %s", "parent_changed": "Parent %s",
    "mesh_changed": "Reshape %s", "modifiers_changed": "Modifiers on %s", "materials_changed": "Materials on %s",
    "edit_selection_changed": "Edit Mode selection on %s",
}
_TRANSFORM_WORDS = (("location", "Move"), ("rotation", "Rotate"), ("scale", "Scale"))


def _name(value):
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= _NAME_CHARS else text[:_NAME_CHARS - 3] + "..."


def _title(identifier):
    words = re.sub(r"[^A-Za-z0-9]+", " ", str(identifier or "")).split()
    return " ".join(w if w.isupper() else w.capitalize() for w in words)


def describe_event(event):
    """A short, human label for one recorded event, e.g. "Extrude Region and Move" or "Move Cube".

    Used by the Replay panel's step readout. Never raises on a malformed event.
    """
    if not isinstance(event, dict):
        return "Unknown step"
    etype = str(event.get("type") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if etype == "operator":
        name = data.get("name")
        text = _name(name) if isinstance(name, str) and name.strip() else ""
        if not text:
            op_id = str(data.get("id") or "")
            text = _title(op_id.rpartition(".")[2]) or "Operation"
    elif etype == "transform_changed":
        changed = data.get("changed") if isinstance(data.get("changed"), list) else []
        verbs = [verb for key, verb in _TRANSFORM_WORDS if key in changed] or ["Transform"]
        text = "%s %s" % (" + ".join(verbs), _name(data.get("object")))
    elif etype == "object_renamed":
        text = "Rename %s to %s" % (_name(data.get("from")), _name(data.get("to")))
    elif etype == "selection_changed":
        count = data.get("count") if isinstance(data.get("count"), int) else None
        active = data.get("active")
        if count == 0:
            text = "Deselect all"
        elif active:
            text = "Select %s" % _name(active) + (" and %d more" % (count - 1) if count and count > 1 else "")
        else:
            text = "Select %d object(s)" % count if count else "Selection"
    elif etype == "mode_changed":
        text = "%s Mode" % _title(str(data.get("to") or "").lower()) if data.get("to") else "Mode change"
    elif etype in ("agent_step_start", "agent_step_end"):
        text = "Agent step %s %s" % (_name(data.get("label") or data.get("step") or ""),
                                     "begins" if etype == "agent_step_start" else "ends")
    elif etype.startswith(schema.CUSTOM_TYPE_PREFIX):
        text = _title(etype[len(schema.CUSTOM_TYPE_PREFIX):]) or "Custom event"
    elif etype in _EVENT_WORDS:
        words = _EVENT_WORDS[etype]
        text = words % _name(data.get("object")) if "%s" in words else words
    else:
        text = etype.replace("_", " ").capitalize() or "Unknown step"
    text = " ".join(text.split())
    return text if len(text) <= _LABEL_CHARS else text[:_LABEL_CHARS - 3] + "..."


def describe_actor(event):
    """("person" | "agent" | "recorder" | "unknown", agent label or None) for an event."""
    if not isinstance(event, dict):
        return "unknown", None
    actor = event.get("actor")
    if actor == "agent":
        agent = event.get("agent")
        return "agent", (_name(agent) if agent else None)
    if actor == "human":
        return "person", None
    if actor == "system":
        return "recorder", None
    return "unknown", None
