"""Replays a recorded session inside Blender.

Used by the add-on's Replay Session panel and by the command-line runner
(``tessera_recorder/blender_runner.py``). The caller passes the ``bpy`` module
in, so this file never imports Blender itself and the core package stays
importable without it. See replay.py for what each step does and FORMAT.md for
the report.

Targets:

* ``current``: the current scene is emptied and the session is rebuilt there
  (the command line uses this on a fresh factory-startup Blender);
* ``new``: a new scene is created and shown (the panel uses this, so the
  user's own scenes are never touched).

Operators run with a 3D View as context in an interactive Blender (where the
recorded interface operations ran) and in the plain script context in
background Blender.

Objects are tracked by their recorded names. In a ``new`` scene inside a file
that already has objects with those names, Blender gives the replayed objects
other names (``Cube.001``); the replay maps them back to the recorded names
before comparing anything.
"""
from __future__ import annotations

import re
from contextlib import contextmanager

from . import blender_scene as bs
from . import replay as rp
from .redact import redact_text, scrub

TOLERANCE = 1e-5
REPLAY_SCENE_MARK = "tessera_replay_scene"      # custom property on scenes made by the replay (and only those)
REPLAY_MAT_MARK = "tessera_replay_material"     # custom property on materials allocated by the replay
REPLAY_MESH_MARK = "tessera_replay_mesh"        # custom property on meshes allocated by the replay
_EDIT_KEYS = ("select_mode", "verts", "edges", "faces")


class ReplayError(Exception):
    """One step could not be replayed as recorded. The message becomes the row's reason."""


class ReplayAbort(Exception):
    """The replay must stop (a safety limit was reached)."""


def _short(exc):
    text = "%s: %s" % (type(exc).__name__, exc)
    text = text.replace("\n", " ").strip()
    return redact_text(text[:300])[0]


def _same(a, b, tolerance=TOLERANCE):
    return bs._close(a, b, tolerance)


def coerce_params(rna, params, depth=0):
    """(keyword arguments, dropped names) for calling an operator with recorded parameters.

    Unknown and read-only properties are dropped; enum-flag lists become sets;
    arrays become tuples; a macro's sub-operator properties (one level) are
    coerced against the sub-operator's own properties.
    """
    kwargs, dropped = {}, []
    properties = getattr(rna, "properties", None)
    for key, value in (params or {}).items():
        prop = properties.get(key) if properties is not None else None
        if prop is None or key == "rna_type":
            dropped.append(key)
            continue
        kind = getattr(prop, "type", None)
        if kind == "POINTER":
            # A macro (extrude_region_move...) holds each sub-operator's settings in a pointer property.
            # Blender 5.0 reports these pointers as read-only, yet they are passed as keyword dictionaries,
            # so they are coerced here, before the read-only check that applies to plain settings.
            fixed = getattr(prop, "fixed_type", None)
            if isinstance(value, dict) and depth == 0 and fixed is not None:
                sub, sub_dropped = coerce_params(fixed, value, depth + 1)
                kwargs[key] = sub
                dropped.extend("%s.%s" % (key, name) for name in sub_dropped)
            else:
                dropped.append(key)
            continue
        if getattr(prop, "is_readonly", False):
            dropped.append(key)
            continue
        if kind == "ENUM" and getattr(prop, "is_enum_flag", False):
            kwargs[key] = set(value) if isinstance(value, list) else {value}
            continue
        length = getattr(prop, "array_length", 0) or 0
        if isinstance(value, list):
            if length and len(value) != length:
                dropped.append(key)
                continue
            kwargs[key] = tuple(value)
            continue
        kwargs[key] = value
    return kwargs, dropped


def _bad_keyword(message, kwargs):
    """Name of the argument a TypeError from an operator call complains about, as a path list."""
    for key in kwargs:
        if re.search(r"\b%s\b" % re.escape(key), message):
            value = kwargs[key]
            if isinstance(value, dict):
                inner = _bad_keyword(message, value)
                if inner:
                    return [key] + inner
            return [key]
    quoted = re.findall(r'"([^"]+)"', message)
    for key, value in kwargs.items():
        if isinstance(value, dict):
            inner = _bad_keyword(message, value)
            if inner:
                return [key] + inner
        values = value if isinstance(value, (set, tuple, list)) else [value]
        if any(str(v) in quoted for v in values):
            return [key]
    return None


class BlenderReplayer:
    def __init__(self, bpy, session, target="current", scene_name=None, rebuild=True,
                 max_vertices=rp.MAX_REPLAY_VERTICES):
        if target not in ("current", "new"):
            raise ValueError("target must be 'current' or 'new'")
        self.bpy = bpy
        self.session = session
        self.target = target
        self.scene_name = scene_name or ("Replay " + session.name)[:60]
        self.rebuild = rebuild
        self.max_vertices = max_vertices
        self.cap = session.geometry_cap
        self.rows = []
        self.scene = None
        self.view_layer = None
        self._by_name = {}      # recorded name -> Blender object
        self._names = {}        # object pointer -> recorded name
        self._mat_by_name = {}  # recorded material name -> replay-owned Blender material
        self._mat_names = {}    # material pointer -> recorded material name
        self._unclaimed = []    # objects made by replayed operators, not yet matched to a recorded name
        self._window = None
        self._area = None
        self._region = None
        self._with_modifiers = True
        self.mutated = False
        self._unresynced = set()  # recorded object names whose Edit Mode numbering/selection failed resync

    # ------------------------------------------------------------ bookkeeping

    @staticmethod
    def _pointer(obj):
        try:
            return obj.as_pointer()
        except (ReferenceError, AttributeError):
            return None

    def _alive(self, obj):
        try:
            return obj is not None and self.scene.objects.get(obj.name) == obj
        except (ReferenceError, AttributeError):
            return False

    def _bind(self, name, obj):
        old = self._by_name.get(name)
        if old is not None:
            self._names.pop(self._pointer(old), None)
        self._by_name[name] = obj
        self._names[self._pointer(obj)] = name
        self._unclaimed = [o for o in self._unclaimed if self._pointer(o) != self._pointer(obj)]

    def _unbind(self, name):
        obj = self._by_name.pop(name, None)
        if obj is not None:
            self._names.pop(self._pointer(obj), None)
        return obj

    def _obj(self, name):
        obj = self._by_name.get(name)
        if obj is not None and not self._alive(obj):
            self._unbind(name)
            return None
        return obj

    def recorded_name(self, obj):
        return self._names.get(self._pointer(obj), obj.name)

    def object_for(self, recorded_name):
        """The replayed Blender object for a recorded object name, or None."""
        return self._obj(recorded_name)

    def _row(self, step, status, action, **extra):
        if status == rp.DIVERGED and step.get("after_operator") and extra.get("reason") and extra.get("resynced"):
            extra["reason"] += (" (this change was noticed right after an operation, so it may combine the "
                                "operation's result with edits made before the recorder's next check)")
        row = rp.row_for(step, status, action, **extra)
        self.rows.append(row)
        return row

    # ---------------------------------------------------------------- context

    def _find_view3d(self):
        context = self.bpy.context
        windows = []
        if getattr(context, "window", None) is not None:
            windows.append(context.window)
        for window in getattr(context.window_manager, "windows", ()):
            if window not in windows:
                windows.append(window)
        for window in windows:
            screen = getattr(window, "screen", None)
            for area in (screen.areas if screen is not None else ()):
                if area.type == "VIEW_3D":
                    region = next((r for r in area.regions if r.type == "WINDOW"), None)
                    return window, area, region
        return (windows[0] if windows else None), None, None

    @contextmanager
    def context(self):
        """Run operators with the replay scene and, when there is one, a 3D View as context."""
        overrides = {}
        if self._window is not None:
            overrides["window"] = self._window
        if self._area is not None:
            overrides["area"] = self._area
        if self._region is not None:
            overrides["region"] = self._region
        if self.bpy.context.scene != self.scene:
            overrides["scene"] = self.scene
            overrides["view_layer"] = self.view_layer
        if not overrides:
            yield
            return
        with self.bpy.context.temp_override(**overrides):
            if self.bpy.context.scene != self.scene:
                raise ReplayAbort("Blender did not accept the replay scene as the operator context")
            yield

    def _active(self):
        return self.view_layer.objects.active

    def _mode(self):
        active = self._active()
        return active.mode if active is not None else "OBJECT"

    def _mode_set(self, obj, mode):
        if obj is None:
            raise ReplayError("no object to switch to %s mode" % mode)
        if obj.mode == mode:
            return False
        self.view_layer.objects.active = obj
        with self.context():
            try:
                self.bpy.ops.object.mode_set(mode=mode)
            except (RuntimeError, TypeError) as exc:
                raise ReplayError("could not switch %s to %s mode (%s)" % (self.recorded_name(obj), mode,
                                                                           _short(exc))) from exc
        if obj.mode != mode:
            raise ReplayError("%s did not enter %s mode" % (self.recorded_name(obj), mode))
        return True

    def _object_mode(self):
        active = self._active()
        if active is not None and active.mode != "OBJECT":
            self._mode_set(active, "OBJECT")
            return True
        return False

    def _selected_names(self):
        names = []
        for obj in self.scene.objects:
            try:
                if obj.select_get(view_layer=self.view_layer):
                    names.append(self.recorded_name(obj))
            except (RuntimeError, ReferenceError):
                pass
        return names

    def _set_selection(self, names, active_name):
        wanted = {self._pointer(o) for o in (self._obj(n) for n in names) if o is not None}
        missing = [n for n in names if self._obj(n) is None]
        for obj in self.scene.objects:
            try:
                obj.select_set(self._pointer(obj) in wanted, view_layer=self.view_layer)
            except (RuntimeError, ReferenceError):
                pass
        if active_name is None:
            self.view_layer.objects.active = None
        else:
            active = self._obj(active_name)
            if active is None:
                missing.append(active_name)
            self.view_layer.objects.active = active
        return missing

    # ------------------------------------------------------------ data helpers

    def recorded_material_name(self, material):
        if material is None:
            return None
        return self._mat_names.get(self._pointer(material), material.name)

    def _materials(self, obj):
        names = []
        for slot in list(getattr(obj, "material_slots", ()))[:bs.MAX_MATERIAL_SLOTS]:
            mat = getattr(slot, "material", None)
            names.append(self.recorded_material_name(mat) if mat is not None else None)
        return names

    def _material(self, name):
        if name is None:
            return None
        material = self._mat_by_name.get(name)
        if material is not None:
            try:
                if self.bpy.data.materials.get(material.name) == material:
                    return material
            except (ReferenceError, AttributeError):
                pass
            self._mat_by_name.pop(name, None)
        # Always allocate a replay-owned material so target='new' never shares user-scene materials (F5).
        material = self.bpy.data.materials.new(name)
        try:
            material[REPLAY_MAT_MARK] = 1
        except (TypeError, AttributeError):
            pass
        self._mat_by_name[name] = material
        self._mat_names[self._pointer(material)] = name
        return material

    def _set_materials(self, obj, names):
        data = obj.data
        slots = getattr(data, "materials", None)
        if slots is None:
            return bool(names)
        slots.clear()
        for name in names or []:
            slots.append(self._material(name))
        return False

    def _set_transform(self, obj, transform):
        if transform.get("location") is not None:
            obj.location = transform["location"]
        mode = transform.get("rotation_mode")
        if mode:
            obj.rotation_mode = mode
        values = transform.get("rotation")
        if values is not None:
            if obj.rotation_mode == "QUATERNION":
                obj.rotation_quaternion = values
            elif obj.rotation_mode == "AXIS_ANGLE":
                obj.rotation_axis_angle = values
            else:
                obj.rotation_euler = values
        if transform.get("scale") is not None:
            obj.scale = transform["scale"]

    @staticmethod
    def _transform(obj):
        mode, values = bs.rotation(obj)
        return {"location": bs.vec(obj.location), "rotation_mode": mode, "rotation": values,
                "scale": bs.vec(obj.scale)}

    def _fill_mesh(self, mesh, document):
        coords, edges = document["vertices"], document["edges"]
        corners, starts, sizes = document["corners"], document["face_starts"], document["face_sizes"]
        mesh.vertices.add(len(coords) // 3)
        mesh.vertices.foreach_set("co", coords)
        mesh.edges.add(len(edges) // 2)
        mesh.edges.foreach_set("vertices", edges)
        mesh.loops.add(len(corners))
        mesh.loops.foreach_set("vertex_index", corners)
        corner_edges = bs.corner_edges(edges, corners, starts, sizes)
        if corner_edges is not None:
            try:
                mesh.loops.foreach_set("edge_index", corner_edges)
            except Exception:  # noqa: BLE001 - optional: Blender derives it when it cannot be set
                pass
        mesh.polygons.add(len(starts))
        mesh.polygons.foreach_set("loop_start", starts)
        try:
            mesh.polygons.foreach_set("loop_total", sizes)  # read-only (derived) in Blender 4.0 and newer
        except Exception:  # noqa: BLE001 - Blender reports a read-only attribute in several ways
            pass
        mesh.update(calc_edges=False)
        validate_fn = getattr(mesh, "validate", None)
        if callable(validate_fn):
            try:
                corrected = validate_fn(verbose=False)
            except TypeError:
                corrected = validate_fn()
            if corrected:
                raise ReplayError("mesh geometry failed Blender Mesh.validate() (invalid topology corrected)")

    def build_mesh(self, name, document, digest):
        """A new mesh from a geometry document. Returns (mesh, exact): exact when the digest matches."""
        mesh = self.bpy.data.meshes.new(name)
        try:
            mesh[REPLAY_MESH_MARK] = 1
        except (TypeError, AttributeError):
            pass
        try:
            exact = self.load_geometry(mesh, document, digest)
        except Exception:
            try:
                self.bpy.data.meshes.remove(mesh)
            except Exception:  # noqa: BLE001
                pass
            raise
        return mesh, exact

    def load_geometry(self, mesh, document, digest):
        """Replace a mesh's geometry (in place) by a geometry document. True when the digest matches."""
        # Validate in a temporary owned mesh first so invalid geometry never mutates the target mesh.
        tmp = self.bpy.data.meshes.new("_tessera_validate_tmp")
        try:
            self._fill_mesh(tmp, document)
        finally:
            try:
                self.bpy.data.meshes.remove(tmp)
            except Exception:  # noqa: BLE001
                pass
        mesh.clear_geometry()
        self._fill_mesh(mesh, document)
        if bs.mesh_digest(mesh, len(mesh.vertices), 10 ** 9) == digest:
            return True
        # Fallback: let Blender build the topology itself (the edge order may then differ).
        mesh.clear_geometry()
        coords = document["vertices"]
        vertices = [coords[i:i + 3] for i in range(0, len(coords), 3)]
        edges = [document["edges"][i:i + 2] for i in range(0, len(document["edges"]), 2)]
        corners = document["corners"]
        faces = [corners[s:s + n] for s, n in zip(document["face_starts"], document["face_sizes"])]
        mesh.from_pydata(vertices, edges, faces)
        mesh.update()
        return bs.mesh_digest(mesh, len(mesh.vertices), 10 ** 9) == digest

    @staticmethod
    def geometry_close(mesh, document, tolerance=1e-4):
        """Same topology as the document and every coordinate within tolerance (relative above 1)."""
        coords, edges, corners, starts, sizes = bs.mesh_arrays(mesh)
        if (list(edges) != document["edges"] or list(corners) != document["corners"]
                or list(starts) != document["face_starts"] or list(sizes) != document["face_sizes"]
                or len(coords) != len(document["vertices"])):
            return False
        return all(abs(a - b) <= tolerance * max(1.0, abs(a), abs(b)) for a, b in zip(coords, document["vertices"]))

    def _geometry_for(self, mesh_info):
        rel = mesh_info.get("geometry_file") if isinstance(mesh_info, dict) else None
        if not rel:
            return None
        try:
            document = self.session.geometry(rel)
        except rp.ReplayRefused as exc:
            raise ReplayError(str(exc)) from exc
        if len(document["vertices"]) // 3 > self.max_vertices:
            raise ReplayAbort("recorded geometry %s has %d vertices, above the replay limit of %d"
                              % (rel, len(document["vertices"]) // 3, self.max_vertices))
        return document

    def _sharing_mesh(self, obj):
        """All MESH objects in the replay scene that share obj.data (including obj itself)."""
        if obj is None or obj.type != "MESH" or obj.data is None:
            return []
        data_ptr = self._pointer(obj.data)
        shared = [
            o for o in self.scene.objects
            if o.type == "MESH" and o.data is not None and self._pointer(o.data) == data_ptr
        ]
        return shared or [obj]

    def _replace_mesh(self, obj, mesh_info, document=None):
        """Give obj's mesh the recorded geometry, in place. Returns True when the digest matches exactly.

        An object in Edit Mode is switched to Object Mode for the change and back afterwards.
        """
        document = document if document is not None else self._geometry_for(mesh_info)
        if document is None:
            raise ReplayError("no geometry was recorded for this mesh state, so it cannot be restored")
        if obj.data is None:
            raise ReplayError("%s has no mesh data" % self.recorded_name(obj))
        self._check_isolation()
        new_v = len(document["vertices"]) // 3
        new_e = len(document.get("edges") or ()) // 2
        new_f = len(document.get("face_starts") or ())
        new_c = len(document.get("corners") or ())
        shared = self._sharing_mesh(obj)
        ov_map = {
            self._pointer(sh): (new_v, new_e, new_f, new_c, bs.read_modifiers(sh, cap=None))
            for sh in shared
        }
        eval_err = self._evaluated_scene_problem(override_map=ov_map)
        if eval_err:
            raise ReplayAbort(eval_err)
        editing = obj.mode == "EDIT"
        if obj.mode != "OBJECT":
            self._mode_set(obj, "OBJECT")
        exact = self.load_geometry(obj.data, document, mesh_info["digest"])
        if editing:
            self._mode_set(obj, "EDIT")
        return exact

    def _mesh_state(self, obj):
        mesh = obj.data
        if mesh is None:
            return None
        if obj.mode == "EDIT":
            try:
                obj.update_from_editmode()
            except (AttributeError, RuntimeError, ReferenceError):
                pass
        return {"vertices": len(mesh.vertices), "edges": len(mesh.edges), "faces": len(mesh.polygons),
                "digest": bs.mesh_digest(mesh, len(mesh.vertices), self.cap)}

    @staticmethod
    def _same_mesh(state, recorded):
        if not isinstance(state, dict) or not isinstance(recorded, dict):
            return state == recorded
        keys = ("vertices", "edges", "faces", "digest") if recorded.get("digest") else ("vertices", "edges", "faces")
        return all(state.get(k) == recorded.get(k) for k in keys)

    def _set_setting(self, owner, key, value):
        prop = owner.bl_rna.properties.get(key)
        if prop is None or prop.is_readonly:
            return "unknown setting %s" % key
        try:
            if prop.type == "POINTER":
                target = value.get("object") if isinstance(value, dict) else None
                setattr(owner, key, self._obj(target) if target else None)
            elif prop.type == "ENUM" and prop.is_enum_flag:
                setattr(owner, key, set(value))
            else:
                setattr(owner, key, value)
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            return "setting %s: %s" % (key, _short(exc))
        return None

    def _apply_modifiers(self, obj, wanted):
        self._check_isolation()
        live_by_key = {
            (m["name"], m["type"]): dict(m.get("settings") or {})
            for m in bs.read_modifiers(obj, cap=None)
            if isinstance(m, dict) and isinstance(m.get("name"), str)
        }
        effective_wanted = []
        for spec in (wanted or ()):
            if not isinstance(spec, dict):
                continue
            refused = rp.modifier_problem(spec)
            if refused:
                # If a live modifier of the same name/type already exists, it stays live untouched!
                key = (spec.get("name"), spec.get("type"))
                if key in live_by_key:
                    effective_wanted.append({"name": spec["name"], "type": spec["type"], "settings": live_by_key[key]})
                continue
            merged = dict(live_by_key.get((spec["name"], spec["type"]), {}))
            merged.update(spec.get("settings") or {})
            effective_wanted.append(dict(spec, settings=merged))
        eval_err = self._evaluated_scene_problem(override_obj=obj, override_mods=effective_wanted)
        if eval_err:
            raise ReplayAbort(eval_err)
        problems = []
        mods = obj.modifiers
        names = [m.get("name") for m in wanted if isinstance(m, dict) and not rp.modifier_problem(m)]
        for mod in list(mods):
            if mod.name not in names:
                mods.remove(mod)
        applied_pos = 0
        for req_idx, spec in enumerate(wanted):
            refused = rp.modifier_problem(spec)
            if refused:
                problems.append(refused)
                continue
            mod = mods.get(spec["name"])
            if mod is not None and mod.type != spec["type"]:
                mods.remove(mod)
                mod = None
            if mod is None:
                try:
                    mod = mods.new(name=spec["name"], type=spec["type"])
                except (TypeError, RuntimeError, ValueError) as exc:
                    problems.append("modifier %s: %s" % (spec["name"], _short(exc)))
                    continue
            mod_failed = False
            for key, value in (spec.get("settings") or {}).items():
                problem = self._set_setting(mod, key, value)
                if problem:
                    problems.append(problem)
                    mod_failed = True
            current = [m.name for m in mods].index(mod.name)
            dest = min(applied_pos, len(mods) - 1)
            applied_pos += 1
            if current != dest:
                try:
                    mods.move(current, dest)
                except (AttributeError, TypeError, RuntimeError) as exc:
                    raise ReplayAbort("could not reorder modifier %s (%s); aborting before subsequent modifier changes"
                                      % (spec["name"], _short(exc))) from exc
            if mod_failed:
                # Immediately re-verify exact ordered effective stack (actual retained live settings
                # for entries up to req_idx + pending ordered updates for entries after req_idx)
                # BEFORE creating, moving, or configuring any subsequent modifiers!
                live_now = list(bs.read_modifiers(obj, cap=None))
                live_by_nm = {m["name"]: dict(m) for m in live_now if isinstance(m, dict) and isinstance(m.get("name"), str)}
                ordered_stack = []
                for j, s in enumerate(wanted):
                    if not isinstance(s, dict):
                        continue
                    sname = s.get("name")
                    if rp.modifier_problem(s):
                        if isinstance(sname, str) and sname in live_by_nm and live_by_nm[sname].get("type") == s.get("type"):
                            ordered_stack.append(live_by_nm[sname])
                        continue
                    if j <= req_idx:
                        if isinstance(sname, str) and sname in live_by_nm:
                            ordered_stack.append(live_by_nm[sname])
                    else:
                        if isinstance(sname, str) and sname in live_by_nm and live_by_nm[sname].get("type") == s.get("type"):
                            merged_s = dict(live_by_nm[sname].get("settings") or {})
                            merged_s.update(s.get("settings") or {})
                            ordered_stack.append(dict(s, settings=merged_s))
                        else:
                            ordered_stack.append(s)
                mid_err = self._evaluated_scene_problem(override_obj=obj, override_mods=ordered_stack)
                if mid_err:
                    raise ReplayAbort(mid_err)
        if problems:
            post_err = self._evaluated_scene_problem()
            if post_err:
                raise ReplayAbort(post_err)
        return problems

    def _modifiers(self, obj):
        return self._translate_modifiers(bs.read_modifiers(obj))

    def _translate_modifiers(self, modifiers):
        """Replace object references in modifier settings by recorded names."""
        out = []
        for mod in modifiers:
            settings = {}
            for key, value in mod["settings"].items():
                if isinstance(value, dict) and "object" in value and value["object"]:
                    target = self.bpy.data.objects.get(value["object"])
                    value = {"object": self.recorded_name(target) if target is not None else value["object"]}
                settings[key] = value
            out.append(dict(mod, settings=settings))
        return scrub(out)

    def _edit_state(self, obj):
        return bs.read_edit_selection(obj, self.scene.tool_settings, 10 ** 9)

    def _apply_edit_selection(self, obj, selection):
        """Set the recorded Edit Mode selection on obj (which must be a mesh in Edit Mode)."""
        if selection.get("omitted"):
            raise ReplayError("the recorded Edit Mode selection was not stored (%s)" % selection["omitted"])
        self._mode_set(obj, "OBJECT")
        mesh = obj.data
        try:
            for key, collection in (("verts", mesh.vertices), ("edges", mesh.edges), ("faces", mesh.polygons)):
                collection.foreach_set("select", bs.from_ranges(selection.get(key) or [], len(collection)))
        except ValueError as exc:
            self._mode_set(obj, "EDIT")
            raise ReplayError("the recorded selection does not fit this mesh (%s)" % exc) from exc
        modes = selection.get("select_mode") or ["VERT"]
        self.scene.tool_settings.mesh_select_mode = tuple(m in modes for m in bs.SELECT_MODES)
        mesh.update()
        self._mode_set(obj, "EDIT")

    # ---------------------------------------------------------- scene setup

    def _clear(self):
        """Empty the replay scene. Objects also linked into other scenes are only unlinked from replay-owned collections."""
        bpy = self.bpy
        scene_ptr = self._pointer(self.scene)
        inside = {self._pointer(o) for o in self.scene.objects}
        other_cols = set()
        for sc in getattr(bpy.data, "scenes", ()) or ():
            if self._pointer(sc) == scene_ptr:
                continue
            sc_col = getattr(sc, "collection", None)
            if sc_col is not None:
                other_cols.add(self._pointer(sc_col))
                for child in getattr(sc_col, "children_recursive", ()) or ():
                    other_cols.add(self._pointer(child))
        active = self.view_layer.objects.active
        non_object_objs = [o for o in self.scene.objects if getattr(o, "mode", "OBJECT") != "OBJECT"]
        if active is not None and getattr(active, "mode", "OBJECT") != "OBJECT" and active not in non_object_objs:
            non_object_objs.append(active)
        if non_object_objs:
            external_data = {
                self._pointer(getattr(o, "data", None))
                for o in (getattr(bpy.data, "objects", ()) or ())
                if self._pointer(o) not in inside and getattr(o, "data", None) is not None
            }
            for obj in non_object_objs:
                others = [s for s in getattr(obj, "users_scene", ()) or () if s != self.scene]
                if others:
                    raise ReplayAbort("%s is in %s mode and also linked into another scene; cleanup refused"
                                      % (self.recorded_name(obj), getattr(obj, "mode", "?")))
                dptr = self._pointer(getattr(obj, "data", None))
                if dptr is not None and dptr in external_data:
                    raise ReplayAbort("%s is in %s mode and shares mesh data outside the replay scene; cleanup refused"
                                      % (self.recorded_name(obj), getattr(obj, "mode", "?")))
            if active is not None and active.mode != "OBJECT":
                with self.context():
                    bpy.ops.object.mode_set(mode="OBJECT")
        meshes = []
        replay_mats = list(self._mat_by_name.values())
        for obj in list(self.scene.objects):
            others = [s for s in getattr(obj, "users_scene", ()) or () if s != self.scene]
            if others:
                for collection in list(getattr(obj, "users_collection", ()) or ()):
                    if collection == self.scene.collection or (
                            hasattr(self.scene, "user_of_id") and self.scene.user_of_id(collection)):
                        if self._pointer(collection) in other_cols:
                            # Shared collection with another scene: detach the collection from replay scene, never unlink obj from it.
                            children = getattr(self.scene.collection, "children", None)
                            if children is not None and getattr(children, "get", lambda _n: None)(getattr(collection, "name", "")) == collection:
                                children.unlink(collection)
                            else:
                                raise ReplayAbort(
                                    "%s is linked through a collection shared with another scene; cleanup refused"
                                    % self.recorded_name(obj))
                        else:
                            collection.objects.unlink(obj)
                continue
            if obj.type == "MESH" and obj.data is not None:
                meshes.append(obj.data)
            bpy.data.objects.remove(obj, do_unlink=True)
        owned_mesh_ptrs = {self._pointer(m) for m in meshes}
        if hasattr(bpy.data, "meshes"):
            for mesh in list(getattr(bpy.data, "meshes", ()) or ()):
                try:
                    is_replay_mesh = (self._pointer(mesh) in owned_mesh_ptrs
                                      or bool(getattr(mesh, "get", lambda _k, _d=None: None)(REPLAY_MESH_MARK)))
                    if is_replay_mesh and getattr(mesh, "users", 0) == 0:
                        bpy.data.meshes.remove(mesh)
                except (ReferenceError, AttributeError, TypeError):
                    pass
        owned_mat_ptrs = {self._pointer(m) for m in replay_mats}
        if hasattr(bpy.data, "materials"):
            for mat in list(getattr(bpy.data, "materials", ()) or ()):
                try:
                    is_replay_mat = (self._pointer(mat) in owned_mat_ptrs
                                     or bool(getattr(mat, "get", lambda _k, _d=None: None)(REPLAY_MAT_MARK)))
                    if is_replay_mat and getattr(mat, "users", 0) == 0:
                        bpy.data.materials.remove(mat)
                except (ReferenceError, AttributeError, TypeError):
                    pass
        self._mat_by_name.clear()
        self._mat_names.clear()

    def _prepare_scene(self):
        self.mutated = True
        bpy = self.bpy
        if getattr(bpy.app, "background", False):
            # Background Blender has no real windows: operators run in the plain script context,
            # the same context a background recording was made in.
            self._window = self._area = self._region = None
        else:
            self._window, self._area, self._region = self._find_view3d()
        if self.target == "new":
            existing = bpy.data.scenes.get(self.scene_name)
            if existing is not None and existing.get(REPLAY_SCENE_MARK):
                self.scene = existing  # an earlier replay (or scrub) of this session: rebuilt in place
            else:
                self.scene = bpy.data.scenes.new(self.scene_name)
                self.scene[REPLAY_SCENE_MARK] = 1
            self.view_layer = self.scene.view_layers[0]
            window = getattr(bpy.context, "window", None) or self._window
            if window is not None:
                window.scene = self.scene
                self._window = window
            if existing is self.scene:
                self._clear()
            return
        self.scene = bpy.context.scene
        self.view_layer = bpy.context.view_layer
        if self.rebuild:
            self._clear()

    def _create_object(self, entry, *, apply_modifiers=True):
        """Create a recorded object (from a snapshot entry or object_added data). Returns (object, notes)."""
        bpy = self.bpy
        name = entry.get("name") or entry.get("object")
        kind = entry.get("type")
        notes = []
        data = None
        if kind == "MESH":
            mesh_info = entry.get("mesh") or {}
            document = self._geometry_for(mesh_info)
            if document is not None:
                add_v = len(document["vertices"]) // 3
                add_e = len(document.get("edges") or ()) // 2
                add_f = len(document.get("face_starts") or ())
                add_c = len(document.get("corners") or ())
            else:
                add_v, add_e, add_f, add_c = 0, 0, 0, 0
            cur_base = self._mesh_vertices()
            if cur_base + add_v > self.max_vertices:
                raise ReplayAbort("adding mesh %s (%d vertices) would grow the scene to %d vertices, "
                                  "above the replay limit of %d"
                                  % (name, add_v, cur_base + add_v, self.max_vertices))
            wanted_mods = entry.get("modifiers") if (apply_modifiers and isinstance(entry.get("modifiers"), list)) else []
            add_eval, add_err = rp.estimate_modifier_vertices(
                add_v, wanted_mods, limit=self.max_vertices,
                base_edges=add_e, base_faces=add_f, base_corners=add_c,
            )
            if add_err:
                raise ReplayAbort(add_err)
            cur_eval, cur_err = self._evaluated_scene_total()
            if cur_err:
                raise ReplayAbort(cur_err)
            if cur_eval + add_eval > self.max_vertices:
                raise ReplayAbort("adding mesh %s would grow scene-wide evaluated geometry to ~%d vertices, "
                                  "above the replay limit of %d"
                                  % (name, cur_eval + add_eval, self.max_vertices))
            if document is not None:
                data, exact = self.build_mesh(name, document, mesh_info.get("digest"))
                if not exact:
                    notes.append("mesh %s rebuilt but its digest differs" % name)
            else:
                data = bpy.data.meshes.new(name)
                try:
                    data[REPLAY_MESH_MARK] = 1
                except (TypeError, AttributeError):
                    pass
                notes.append("no geometry recorded for mesh %s; created empty" % name)
        elif kind == "CAMERA":
            data = bpy.data.cameras.new(name)
        elif kind == "LIGHT":
            data = bpy.data.lights.new(name, type="POINT")
        elif kind != "EMPTY":
            notes.append("%s objects are not rebuilt; %s is an empty placeholder" % (kind, name))
        obj = bpy.data.objects.new(name, data)
        self.scene.collection.objects.link(obj)
        self._bind(name, obj)
        self._set_transform(obj, entry)
        if data is not None and entry.get("materials"):
            if self._set_materials(obj, entry["materials"]):
                notes.append("materials of %s not restored" % name)
        if apply_modifiers and entry.get("modifiers"):
            notes.extend(self._apply_modifiers(obj, entry["modifiers"]))
        if entry.get("parent"):
            parent = self._obj(entry["parent"])
            if parent is not None:
                obj.parent = parent
            elif apply_modifiers:
                notes.append("parent %s is not in the replay" % entry["parent"])
        return obj, notes

    def _start(self, step, notes=None):
        document = self.session.snapshot(step["data"].get("file"))
        objects = [o for o in document.get("objects") or [] if isinstance(o, dict)]
        names_seen = set()
        for entry in objects:
            ename = entry.get("name")
            if isinstance(ename, str):
                if ename in names_seen:
                    raise rp.ReplayRefused(
                        "start snapshot contains duplicate object name %r; replay cannot bind objects unambiguously"
                        % (ename,))
                names_seen.add(ename)
        self._with_modifiers = any("modifiers" in o for o in objects) or self.session.format_version != 1
        notes = list(notes or [])
        planned = sum(entry["mesh"]["vertices"] for entry in objects
                      if isinstance(entry.get("mesh"), dict) and isinstance(entry["mesh"].get("vertices"), int))
        if planned > self.max_vertices:
            raise ReplayAbort("the start snapshot has %d mesh vertices, above the replay limit of %d"
                              % (planned, self.max_vertices))
        if self.rebuild:
            # Pass 1: create and bind every object so forward/self references resolve in pass 2.
            created = []
            for entry in objects:
                obj, more = self._create_object(entry, apply_modifiers=False)
                notes.extend(more)
                created.append((entry, obj))
            # Pass 2: resolve parents and modifier stacks (which may reference later objects).
            for entry, obj in created:
                if entry.get("parent"):
                    parent = self._obj(entry["parent"])
                    if parent is not None:
                        obj.parent = parent
                if entry.get("modifiers"):
                    notes.extend(self._apply_modifiers(obj, entry["modifiers"]))
        else:
            for entry in objects:
                obj = self.scene.objects.get(entry["name"])
                if obj is not None:
                    self._bind(entry["name"], obj)
                else:
                    notes.append("%s is not in the start file" % entry["name"])
            eval_err = self._evaluated_scene_problem()
            if eval_err:
                raise ReplayAbort(eval_err)
        selected = document.get("selected")
        if isinstance(selected, list):
            notes.extend("selection: %s missing" % n for n in self._set_selection(selected, document.get("active")))
        mode = document.get("mode")
        active = self._active()
        if mode and mode != "OBJECT" and active is not None:
            try:
                self._mode_set(active, mode)
            except ReplayError as exc:
                notes.append(str(exc))
        self._compare_snapshot(step, document, action="start_state", notes=notes)

    # ------------------------------------------------------------- snapshots

    def replay_objects(self):
        payload = bs.snapshot_payload(self.scene, self.view_layer, self.cap, False)
        objects = []
        for entry in payload["objects"]:
            obj = self.scene.objects.get(entry["name"])
            entry = dict(entry)
            if obj is not None:
                entry["name"] = self.recorded_name(obj)
                if obj.parent is not None:
                    entry["parent"] = self.recorded_name(obj.parent)
                entry["materials"] = self._materials(obj)
                entry["modifiers"] = self._modifiers(obj)
            objects.append(entry)
        objects = scrub(objects)
        if not self._with_modifiers:
            for entry in objects:
                entry.pop("modifiers", None)
        return objects

    def scene_digest(self):
        return bs.scene_digest(self.replay_objects(), self._with_modifiers)

    def _compare_snapshot(self, step, document=None, action="compare", notes=None):
        if document is None:
            document = self.session.snapshot(step["data"].get("file"))
        recorded = [o for o in document.get("objects") or [] if isinstance(o, dict)]
        recorded_digest = document.get("scene_digest") or bs.scene_digest(recorded, self._with_modifiers)
        replayed = self.replay_objects()
        replayed_digest = bs.scene_digest(replayed, self._with_modifiers)
        exact = replayed_digest == recorded_digest
        differences = [] if exact else bs.compare_scenes(recorded, replayed, TOLERANCE, self._with_modifiers)
        matched = exact or not differences
        info = {"file": step["data"].get("file"), "recorded_digest": recorded_digest,
                "replayed_digest": replayed_digest, "matched": matched, "exact": exact}
        if differences:
            info["differences"] = differences[:10]
        reason = None if matched else "replayed scene differs from the snapshot: " + "; ".join(differences[:3])
        self._row(step, rp.OK if matched else rp.DIVERGED, action, snapshot=info, reason=reason,
                  notes=notes or None)

    # -------------------------------------------------------------- operators

    def _apply_op_context(self, data):
        changes = []
        mode = data.get("mode") or "OBJECT"
        active_name = data.get("active")
        selected = data.get("selected") if isinstance(data.get("selected"), list) else []
        want_active = self._obj(active_name) if active_name else None
        if active_name and want_active is None:
            changes.append("recorded active object %s is not in the replay" % active_name)
        selection_ok = len(selected) >= 64 or sorted(selected) == sorted(self._selected_names())
        if (want_active is not None and want_active != self._active()) or not selection_ok:
            if self._object_mode():
                changes.append("mode OBJECT")
            if not selection_ok:
                self._set_selection(selected, active_name)
                changes.append("selection")
            else:
                self.view_layer.objects.active = want_active
                changes.append("active object")
        target = self._active()
        if target is not None and mode != target.mode:
            self._mode_set(target, mode)
            changes.append("mode " + mode)
        edit = data.get("edit")
        if mode == "EDIT" and isinstance(edit, dict) and target is not None and not edit.get("omitted"):
            current = self._edit_state(target)
            if not all(current.get(k) == edit.get(k) for k in _EDIT_KEYS):
                self._apply_edit_selection(target, edit)
                changes.append("edit selection")
        return changes

    _GROWTH_PARAM_KEYS = frozenset(rp.OPERATOR_LIMITS) | {"span", "index", "use_selected_objects"}
    _OP_DEFAULT_OVERRIDES = {
        ("mesh.spin", "steps"): 12,
        ("object.modifier_move_to_index", "index"): 0,
        ("mesh.subdivide", "number_cuts"): 1,
        ("mesh.bevel", "segments"): 1,
        ("mesh.primitive_uv_sphere_add", "segments"): 32,
        ("mesh.primitive_uv_sphere_add", "ring_count"): 16,
        ("mesh.primitive_ico_sphere_add", "subdivisions"): 2,
        ("mesh.primitive_grid_add", "x_subdivisions"): 10,
        ("mesh.primitive_grid_add", "y_subdivisions"): 10,
        ("mesh.primitive_cylinder_add", "vertices"): 32,
        ("mesh.primitive_cone_add", "vertices"): 32,
        ("mesh.primitive_circle_add", "vertices"): 32,
        ("mesh.primitive_torus_add", "major_segments"): 48,
        ("mesh.primitive_torus_add", "minor_segments"): 12,
    }

    def _op_rna_bounds(self, op_id):
        """Resolve effective integer RNA (defaults, hard_mins) for op_id."""
        defaults = {}
        mins = {}
        module, _, name = str(op_id or "").partition(".")
        if module and name:
            try:
                fn = getattr(getattr(self.bpy.ops, module), name)
                rna = fn.get_rna_type()
                for prop in getattr(rna, "properties", ()) or ():
                    ident = getattr(prop, "identifier", None)
                    if ident in self._GROWTH_PARAM_KEYS:
                        dval = getattr(prop, "default", None)
                        if isinstance(dval, int) and not isinstance(dval, bool):
                            defaults[ident] = dval
                        hmin = getattr(prop, "hard_min", None)
                        if isinstance(hmin, int) and not isinstance(hmin, bool) and hmin > -10 ** 8:
                            mins[ident] = hmin
            except (AttributeError, KeyError, RuntimeError, TypeError):
                pass
        return defaults, mins

    def _call(self, op_id, params):
        module, _, name = op_id.partition(".")
        try:
            function = getattr(getattr(self.bpy.ops, module), name)
            rna = function.get_rna_type()
        except (AttributeError, KeyError, RuntimeError) as exc:
            raise ReplayError("operator %s is not available in this Blender" % op_id) from exc
        kwargs, dropped = coerce_params(rna, params)
        if any(d.split(".")[-1] in self._GROWTH_PARAM_KEYS for d in dropped):
            recheck = self._growth_problem(op_id, kwargs)
            if recheck:
                raise ReplayError("dropping growth parameter(s) made %s exceed budget: %s" % (op_id, recheck))
        with self.context():
            if not function.poll():
                raise ReplayError("operator %s cannot run in the replayed context (its poll check failed)" % op_id)
            for _attempt in range(8):
                try:
                    return function("EXEC_DEFAULT", **kwargs), dropped
                except TypeError as exc:
                    path = _bad_keyword(str(exc), kwargs)
                    if not path:
                        raise ReplayError("operator %s rejected its parameters (%s)" % (op_id, _short(exc))) from exc
                    holder = kwargs
                    for key in path[:-1]:
                        holder = holder[key]
                    holder.pop(path[-1], None)
                    dropped.append(".".join(path))
                    if path[-1] in self._GROWTH_PARAM_KEYS:
                        recheck = self._growth_problem(op_id, kwargs)
                        if recheck:
                            raise ReplayError("dropping %s made %s exceed budget: %s"
                                              % (path[-1], op_id, recheck)) from exc
                except RuntimeError as exc:
                    raise ReplayError("operator %s failed (%s)" % (op_id, _short(exc))) from exc
        raise ReplayError("operator %s rejected its parameters" % op_id)

    def _operator(self, step):
        data = step["data"]
        if step.get("skip"):
            self._row(step, rp.SKIPPED, "skip", reason=step["skip"]["reason"], skip_class=step["skip"]["class"])
            return
        params, problem = rp.sanitize_params(data.get("params"))
        eff_active = None
        eff_selected = None
        if step.get("apply_context"):
            if data.get("active"):
                eff_active = self._obj(data.get("active"))
            if isinstance(data.get("selected"), list):
                eff_selected = data.get("selected")
        eff_mode = data.get("mode") if step.get("apply_context") else None
        self._check_isolation()
        self._sync_edit_meshes()
        # Block dependent Edit Mode operators on objects whose numbering/selection failed resync (F8).
        op_id = str(data.get("id") or "")
        if self._unresynced and (op_id.startswith("mesh.") or op_id.startswith("transform.")):
            check_objs = [o for o in self.scene.objects if getattr(o, "mode", "OBJECT") == "EDIT"]
            if eff_active is not None:
                check_objs.append(eff_active)
            elif self._active() is not None:
                check_objs.append(self._active())
            if eff_selected:
                check_objs.extend(o for o in (self._obj(n) for n in eff_selected) if o is not None)
            in_edit_now = (eff_mode == "EDIT") or any(getattr(o, "mode", "OBJECT") == "EDIT" for o in check_objs)
            if in_edit_now and any(self.recorded_name(o) in self._unresynced for o in check_objs):
                self._row(step, rp.SKIPPED, "skip", skip_class="unresynced_mesh",
                          reason="object numbering/selection failed to resynchronize; skipping dependent Edit Mode operation")
                return
        problem = (problem
                   or rp.operator_problem(data.get("id"), params)
                   or self._growth_problem(data.get("id"), params, target_active=eff_active,
                                           target_selected=eff_selected, target_mode=eff_mode))
        if problem:
            self._row(step, rp.SKIPPED, "skip", reason=problem, skip_class="parameter_limit")
            return
        self._check_isolation()
        changes = self._apply_op_context(data) if step.get("apply_context") else []
        self._sync_edit_meshes()
        post_problem = self._growth_problem(data.get("id"), params)
        if post_problem:
            self._row(step, rp.SKIPPED, "skip", reason=post_problem, skip_class="parameter_limit")
            return
        self._check_isolation()
        before = {self._pointer(o) for o in self.scene.objects}
        before_mats = {self._pointer(m) for m in (getattr(self.bpy.data, "materials", ()) or ())}
        result, dropped = self._call(data["id"], params)
        for obj in self.scene.objects:
            if self._pointer(obj) not in before and self._pointer(obj) not in self._names:
                if obj.type == "MESH" and obj.data is not None:
                    try:
                        obj.data[REPLAY_MESH_MARK] = 1
                    except (TypeError, AttributeError):
                        pass
                self._unclaimed.append(obj)
        for mat in (getattr(self.bpy.data, "materials", ()) or ()):
            if self._pointer(mat) not in before_mats:
                try:
                    mat[REPLAY_MAT_MARK] = 1
                except (TypeError, AttributeError):
                    pass
        for name in list(self._by_name):
            self._obj(name)  # forget objects the operator removed
        if op_id == "object.delete" and hasattr(self.bpy.data, "meshes"):
            for mesh in list(getattr(self.bpy.data, "meshes", ()) or ()):
                try:
                    if bool(getattr(mesh, "get", lambda _k, _d=None: None)(REPLAY_MESH_MARK)) and getattr(mesh, "users", 0) == 0:
                        self.bpy.data.meshes.remove(mesh)
                except (ReferenceError, AttributeError, TypeError):
                    pass
        self._check_isolation()
        finished = "FINISHED" in (result or ())
        self._row(step, rp.OK if finished else rp.DIVERGED, "executed",
                  reason=None if finished else "operator returned %s" % sorted(result or ()),
                  context_changes=changes or None, params_dropped=dropped or None)

    # ------------------------------------------------------------ scene events

    def _state(self, step):
        handler = getattr(self, "_on_" + step["type"])
        handler(step, step["data"])

    def _need(self, name):
        obj = self._obj(name)
        if obj is None:
            raise ReplayError("object %s is not in the replay" % name)
        return obj

    def _on_object_added(self, step, data):
        name, kind = data.get("object"), data.get("type")
        obj = self._obj(name)
        if obj is None:
            candidates = [o for o in self._unclaimed if self._alive(o) and o.type == kind]
            obj = next((o for o in candidates if o.name == name), None) or (candidates[-1] if candidates else None)
            if obj is not None:
                self._bind(name, obj)
        if obj is None:
            obj, notes = self._create_object(data)
            mesh = data.get("mesh")
            if notes or (isinstance(mesh, dict) and not self._same_mesh(self._mesh_state(obj), mesh)):
                self._row(step, rp.DIVERGED, "applied", reason="; ".join(notes) or "mesh differs", resynced=False)
            else:
                self._row(step, rp.OK, "applied")
            return
        problems, notes, resynced = [], None, True
        self._check_isolation()
        if obj.type != kind:
            problems.append("type %s, recorded %s" % (obj.type, kind))
            resynced = False
        mesh = data.get("mesh")
        if isinstance(mesh, dict) and obj.type == "MESH":
            status, _action, extra = self._restore_mesh(obj, self._mesh_state(obj), None, mesh)
            if status != rp.OK:
                problems.append(extra.get("reason") or "mesh differs")
                if extra.get("resynced") is False:
                    resynced = False
            notes = extra.get("notes")
        if not _same(self._transform(obj), {k: data.get(k) for k in ("location", "rotation_mode", "rotation", "scale")}):
            problems.append("transform differs")
            self._set_transform(obj, data)
        if "parent" in data:
            wanted_parent = data["parent"]
            cur_parent = self.recorded_name(obj.parent) if obj.parent is not None else None
            if cur_parent != wanted_parent:
                if wanted_parent is None:
                    obj.parent = None
                    problems.append("parent differs")
                else:
                    parent = self._obj(wanted_parent)
                    if parent is not None:
                        obj.parent = parent
                        problems.append("parent differs")
                    else:
                        problems.append("parent %s is not in the replay" % wanted_parent)
                        resynced = False
        if "materials" in data and getattr(obj, "data", None) is not None:
            wanted_mats = data["materials"] or []
            if self._materials(obj) != wanted_mats:
                if self._set_materials(obj, wanted_mats):
                    problems.append("materials not restored")
                    resynced = False
                else:
                    problems.append("materials differ")
        if "modifiers" in data:
            wanted_mods = data["modifiers"] or []
            if self._modifiers(obj) != wanted_mods:
                mod_probs = self._apply_modifiers(obj, wanted_mods)
                problems.append("modifiers differ")
                if mod_probs:
                    problems.extend(mod_probs)
                    resynced = False
        if problems:
            self._row(step, rp.DIVERGED, "verified", reason="; ".join(problems), resynced=resynced)
        else:
            self._row(step, rp.OK, "verified", notes=notes)

    def _on_object_removed(self, step, data):
        obj = self._obj(data.get("object"))
        if obj is None:
            self._row(step, rp.OK, "verified")
            return
        self._check_isolation()
        self._object_mode()
        mesh = obj.data if (obj.type == "MESH" and obj.data is not None) else None
        self._unbind(data.get("object"))
        self._unresynced.discard(data.get("object"))
        self.bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and hasattr(self.bpy.data, "meshes"):
            try:
                is_replay_mesh = bool(getattr(mesh, "get", lambda _k, _d=None: None)(REPLAY_MESH_MARK))
                if is_replay_mesh and getattr(mesh, "users", 0) == 0:
                    self.bpy.data.meshes.remove(mesh)
            except (ReferenceError, AttributeError, TypeError):
                pass
        self._row(step, rp.OK, "applied")

    def _on_object_renamed(self, step, data):
        old, new = data.get("from"), data.get("to")
        if self._obj(new) is not None and self._obj(old) is None:
            self._row(step, rp.OK, "verified")
            return
        if new != old and self._obj(new) is not None and self._obj(old) is not None:
            raise ReplayAbort("rename from %r to %r collides with another live object" % (old, new))
        obj = self._need(old)
        self._check_isolation()
        self._unbind(old)
        if old in self._unresynced:
            self._unresynced.discard(old)
            self._unresynced.add(new)
        obj.name = new
        self._bind(new, obj)
        self._row(step, rp.OK, "applied")

    def _on_parent_changed(self, step, data):
        obj = self._need(data.get("object"))
        current = self.recorded_name(obj.parent) if obj.parent is not None else None
        if current == data.get("to"):
            self._row(step, rp.OK, "verified")
            return
        self._check_isolation()
        target = self._obj(data["to"]) if data.get("to") else None
        if data.get("to") and target is None:
            raise ReplayError("parent %s is not in the replay" % data["to"])
        obj.parent = target
        self._row(step, rp.OK if current == data.get("from") else rp.DIVERGED, "applied",
                  reason=None if current == data.get("from") else "parent was %s" % current)

    def _check_apply(self, step, current, before, after, apply, what):
        if _same(current, after):
            self._row(step, rp.OK, "verified")
        elif _same(current, before):
            self._check_isolation()
            apply()
            self._row(step, rp.OK, "applied")
        else:
            self._check_isolation()
            apply()
            self._row(step, rp.DIVERGED, "applied", resynced=True,
                      reason="%s in the replay was %s, recorded before %s, after %s"
                      % (what, _brief(current), _brief(before), _brief(after)))

    def _on_transform_changed(self, step, data):
        obj = self._need(data.get("object"))
        self._check_apply(step, self._transform(obj), data.get("before"), data.get("after"),
                          lambda: self._set_transform(obj, data.get("after") or {}), "transform")

    def _on_materials_changed(self, step, data):
        obj = self._need(data.get("object"))
        self._check_apply(step, self._materials(obj), data.get("before"), data.get("after"),
                          lambda: self._set_materials(obj, data.get("after") or []), "materials")

    def _on_modifiers_changed(self, step, data):
        obj = self._need(data.get("object"))
        problems = []

        def apply():
            problems.extend(self._apply_modifiers(obj, data.get("after") or []))

        self._check_apply(step, self._modifiers(obj), data.get("before") or [], data.get("after") or [], apply,
                          "modifiers")
        if problems:
            self.rows[-1].update(status=rp.DIVERGED, reason="; ".join(problems[:5]))

    def _restore_mesh(self, obj, current, before, recorded):
        """Bring obj's mesh to a recorded state. Returns (status, action, extra row fields)."""
        if self._same_mesh(current, recorded):
            self._unresynced.discard(self.recorded_name(obj))
            return rp.OK, "verified", {}
        if not (isinstance(recorded, dict) and recorded.get("geometry_file")):
            return rp.DIVERGED, "verified", {
                "resynced": False,
                "reason": "mesh in the replay is %s, recorded %s; no geometry was recorded to restore it"
                          % (_brief(current), _brief(recorded))}
        document = self._geometry_for(recorded)
        close = obj.data is not None and self.geometry_close(obj.data, document)
        difference = "the object has no mesh"
        if not close and obj.data is not None:
            # Blender numbers new elements in an order that can change from run to run (an extrusion's
            # new vertices, for example), which changes the digest but not the mesh. Compare the
            # shape itself, then restore the recorded numbering so later recorded selections line up.
            difference = bs.shape_difference(bs.mesh_arrays(obj.data), document)
        exact = self._replace_mesh(obj, recorded, document)
        if not exact:
            return rp.DIVERGED, "applied", {"resynced": False,
                                            "reason": "the restored geometry does not match its recorded digest"}
        self._unresynced.discard(self.recorded_name(obj))
        if close:
            return rp.OK, "applied", {"notes": "matched the recorded geometry within tolerance; exact values restored"}
        if difference is None:
            return rp.OK, "applied", {"notes": "the same mesh as recorded with its elements numbered differently; "
                                               "the recorded numbering was restored"}
        if before is not None and self._same_mesh(current, before):
            return rp.OK, "applied", {}
        return rp.DIVERGED, "applied", {
            "resynced": True,
            "reason": "mesh in the replay was %s, recorded before %s, after %s; first difference: %s"
                      % (_brief(current), _brief(before), _brief(recorded), difference)}

    def _on_mesh_changed(self, step, data):
        self._check_isolation()
        obj = self._need(data.get("object"))
        status, action, extra = self._restore_mesh(obj, self._mesh_state(obj), data.get("before"), data.get("after"))
        self._row(step, status, action, **extra)

    def _on_selection_changed(self, step, data):
        selected = data.get("selected") if isinstance(data.get("selected"), list) else []
        truncated = isinstance(data.get("count"), int) and data["count"] > len(selected)
        active = self._active()
        current = (sorted(self._selected_names()), self.recorded_name(active) if active is not None else None)
        if current == (sorted(selected), data.get("active")):
            self._row(step, rp.OK, "verified")
            return
        self._check_isolation()
        if self._mode() == "OBJECT" or data.get("active") != current[1]:
            self._object_mode()
        missing = self._set_selection(selected, data.get("active"))
        if missing:
            self._row(step, rp.DIVERGED, "applied", reason="not in the replay: " + ", ".join(missing[:5]))
        else:
            self._row(step, rp.OK, "applied", notes="only the first %d names were recorded" % len(selected)
                      if truncated else None)

    def _on_mode_changed(self, step, data):
        target = self._obj(data.get("object")) if data.get("object") else self._active()
        current = self._mode()
        if target is not None and target.mode == data.get("to") and self._active() == target:
            self._row(step, rp.OK, "verified")
            return
        if target is None:
            raise ReplayError("no active object to switch to %s mode" % data.get("to"))
        self._check_isolation()
        self._object_mode()
        self.view_layer.objects.active = target
        self._mode_set(target, data.get("to"))
        self._row(step, rp.OK if current == data.get("from") else rp.DIVERGED, "applied",
                  reason=None if current == data.get("from") else "mode was %s" % current)

    def _on_edit_selection_changed(self, step, data):
        if data.get("omitted"):
            self._row(step, rp.SKIPPED, "skip", skip_class="selection_not_stored",
                      reason="the Edit Mode selection was not stored (%s)" % data["omitted"])
            return
        self._check_isolation()
        obj = self._need(data.get("object"))
        if obj.mode != "EDIT":
            raise ReplayError("%s is not in Edit Mode in the replay" % data.get("object"))
        current = self._edit_state(obj)
        if step.get("after_operator"):
            renumbered = self._renumber_like_recording(step, obj, current, data)
            if isinstance(renumbered, tuple) and renumbered[0] == "inconclusive":
                diff, later, document = renumbered[1], renumbered[2], renumbered[3]
                reason = "mesh numbering differed after operation and vertex correspondence could not be verified"
                if diff:
                    reason += "; first difference: %s" % diff
                restored = False
                if later is not None and document is not None:
                    try:
                        restored = bool(self._replace_mesh(obj, later, document))
                    except ReplayError:
                        restored = False
                if restored:
                    self._unresynced.discard(self.recorded_name(obj))
                    self._apply_edit_selection(obj, data)
                    self._row(step, rp.DIVERGED, "applied", resynced=True, reason=reason)
                else:
                    self._unresynced.add(self.recorded_name(obj))
                    self._row(step, rp.DIVERGED, "verified", resynced=False, reason=reason)
                return
            if isinstance(renumbered, bool):
                self._check_isolation()
                self._apply_edit_selection(obj, data)
                if renumbered:
                    self._row(step, rp.OK, "applied", notes="the operation numbered the mesh differently; the "
                                                            "recorded numbering and selection were restored")
                else:
                    self._row(step, rp.DIVERGED, "applied", resynced=True,
                              reason="the replayed Edit Mode selection selects other elements than the recorded one")
                return
        if all(current.get(k) == data.get(k) for k in _EDIT_KEYS):
            self._row(step, rp.OK, "verified")
            return
        previous = step.get("previous_edit")
        self._check_isolation()
        self._apply_edit_selection(obj, data)
        if previous is None or all(current.get(k) == previous.get(k) for k in _EDIT_KEYS):
            self._row(step, rp.OK, "applied")
        else:
            self._row(step, rp.DIVERGED, "applied", resynced=True,
                      reason="the replayed Edit Mode selection differed from the recorded one")

    _SHAPE_NEUTRAL = frozenset({"mode_changed", "selection_changed", "edit_selection_changed", "snapshot"})
    _SHAPE_NEUTRAL_OPS = frozenset({"object.editmode_toggle", "object.mode_set", "mesh.select_all",
                                    "mesh.select_mode", "object.select_all"})

    def _renumber_like_recording(self, step, obj, current, recorded):
        """After an operation, give obj's mesh the recorded numbering when only the numbering differs.

        Blender can number an operation's new elements differently from run to run,
        so a recorded Edit Mode selection (stored by index) would point at other
        elements. The recorded result of the same operation is the next mesh_changed
        of this object (only mode and selection changes may come between). Returns
        None when that cannot be established, True when the mesh was renumbered and
        the replay selected the same vertices as the recording, False when it was
        renumbered but the replay had selected other vertices.
        """
        name = self.recorded_name(obj)
        later = None
        for event in self.session.events:
            seq = event.get("seq")
            if not isinstance(seq, int) or seq <= step["seq"]:
                continue
            etype, data = event.get("type"), event.get("data") if isinstance(event.get("data"), dict) else {}
            if etype == "mesh_changed" and data.get("object") == name:
                later = data.get("after")
                break
            if etype in self._SHAPE_NEUTRAL or etype in rp.MARKER_TYPES or (
                    etype == "operator" and data.get("id") in self._SHAPE_NEUTRAL_OPS):
                continue
            return "no_later"
        if not (isinstance(later, dict) and later.get("geometry_file")):
            return "no_later"
        document = self._geometry_for(later)
        self._mesh_state(obj)  # brings Edit Mode changes into the mesh
        if later.get("digest") and bs.mesh_digest(obj.data, len(obj.data.vertices), 10 ** 9) == later.get("digest"):
            return "exact_digest"
        arrays = bs.mesh_arrays(obj.data)
        diff = bs.shape_difference(arrays, document)
        if diff is not None:
            return ("inconclusive", diff, later, document)
        mapping = bs.match_vertices(list(arrays[0]), document["vertices"])
        if mapping is None:
            return ("inconclusive", None, later, document)
        v_flags = bs.from_ranges(current.get("verts") or [], len(mapping))
        replay_verts = {mapping[i] for i, flag in enumerate(v_flags) if flag}
        wanted_verts = {i for i, flag in enumerate(bs.from_ranges(recorded.get("verts") or [], len(mapping))) if flag}

        cur_edges = list(arrays[1])
        rec_edges = document["edges"]
        e_flags = bs.from_ranges(current.get("edges") or [], len(cur_edges) // 2)
        replay_edges = {frozenset((mapping[cur_edges[2 * i]], mapping[cur_edges[2 * i + 1]]))
                        for i, flag in enumerate(e_flags) if flag}
        we_flags = bs.from_ranges(recorded.get("edges") or [], len(rec_edges) // 2)
        wanted_edges = {frozenset((rec_edges[2 * i], rec_edges[2 * i + 1]))
                        for i, flag in enumerate(we_flags) if flag}

        def _canon_face(loop):
            first = loop.index(min(loop))
            return tuple(loop[first:] + loop[:first])

        cur_corners, cur_starts, cur_sizes = list(arrays[2]), list(arrays[3]), list(arrays[4])
        f_flags = bs.from_ranges(current.get("faces") or [], len(cur_starts))
        replay_faces = {_canon_face([mapping[cur_corners[cur_starts[i] + k]] for k in range(cur_sizes[i])])
                        for i, flag in enumerate(f_flags) if flag}
        rec_corners, rec_starts, rec_sizes = document["corners"], document["face_starts"], document["face_sizes"]
        wf_flags = bs.from_ranges(recorded.get("faces") or [], len(rec_starts))
        wanted_faces = {_canon_face([rec_corners[rec_starts[i] + k] for k in range(rec_sizes[i])])
                        for i, flag in enumerate(wf_flags) if flag}

        mode_ok = current.get("select_mode") == recorded.get("select_mode")
        if not self._replace_mesh(obj, later, document):
            return ("inconclusive", None, None, None)
        return (mode_ok and replay_verts == wanted_verts
                and replay_edges == wanted_edges and replay_faces == wanted_faces)

    # -------------------------------------------------------------------- run

    def _sync_edit_meshes(self):
        """Flush live Edit Mode geometry into obj.data after enforcing isolation; fail closed on sync error."""
        edit_objs = [o for o in self.scene.objects
                     if o.type == "MESH" and o.data is not None and getattr(o, "mode", "OBJECT") == "EDIT"]
        if not edit_objs:
            return
        self._check_isolation()
        for obj in edit_objs:
            upd = getattr(obj, "update_from_editmode", None)
            if callable(upd):
                try:
                    ok = upd()
                except (RuntimeError, ReferenceError) as exc:
                    raise ReplayAbort("could not synchronize Edit Mode geometry for %s (%s); refusing stale budget check"
                                      % (self.recorded_name(obj), _short(exc))) from exc
                if ok is False:
                    raise ReplayAbort("could not synchronize Edit Mode geometry for %s (returned False); refusing stale budget check"
                                      % (self.recorded_name(obj),))

    def _mesh_vertices(self):
        return sum(len(o.data.vertices) for o in self.scene.objects if o.type == "MESH" and o.data is not None)

    @staticmethod
    def _obj_topo(obj):
        data = obj.data
        v = len(data.vertices)
        e = len(data.edges) if hasattr(data, "edges") else None
        f = len(data.polygons) if hasattr(data, "polygons") else None
        c = len(data.loops) if hasattr(data, "loops") else None
        return v, e, f, c

    def _evaluated_scene_total(self, override_obj=None, override_verts=None, override_mods=None,
                               override_map=None, override_corners=None, override_topo=None,
                               exclude_ptrs=None):
        """Return (total_evaluated_vertices, problem_or_None) using untruncated modifier stacks and full (V,E,F,C)."""
        total_eval = 0
        ov_ptr = self._pointer(override_obj) if override_obj is not None else None
        for obj in self.scene.objects:
            if obj.type != "MESH" or obj.data is None:
                continue
            ptr = self._pointer(obj)
            if exclude_ptrs and ptr in exclude_ptrs:
                continue
            raw_v, raw_e, raw_f, raw_c = self._obj_topo(obj)
            if override_map and ptr in override_map:
                entry = override_map[ptr]
                if len(entry) == 5:
                    base_v, base_e, base_f, base_c, mods = entry
                else:
                    base_v, mods = entry
                    scale_num, scale_den = max(1, base_v), max(1, raw_v)
                    base_e = None if raw_e is None else (raw_e * scale_num + scale_den - 1) // scale_den
                    base_f = None if raw_f is None else (raw_f * scale_num + scale_den - 1) // scale_den
                    base_c = None if raw_c is None else (raw_c * scale_num + scale_den - 1) // scale_den
            else:
                is_ov = ov_ptr is not None and ptr == ov_ptr
                mods = override_mods if (is_ov and override_mods is not None) else bs.read_modifiers(obj, cap=None)
                if is_ov and override_topo is not None:
                    base_v, base_e, base_f, base_c = override_topo
                else:
                    base_v = override_verts if (is_ov and override_verts is not None) else raw_v
                    if is_ov and override_verts is not None:
                        scale_num, scale_den = max(1, base_v), max(1, raw_v)
                        base_e = None if raw_e is None else (raw_e * scale_num + scale_den - 1) // scale_den
                        base_f = None if raw_f is None else (raw_f * scale_num + scale_den - 1) // scale_den
                        base_c = (int(override_corners) if override_corners is not None
                                  else (None if raw_c is None else (raw_c * scale_num + scale_den - 1) // scale_den))
                    else:
                        base_e, base_f = raw_e, raw_f
                        base_c = int(override_corners) if (is_ov and override_corners is not None) else raw_c
            est, err = rp.estimate_modifier_vertices(
                base_v, mods, limit=self.max_vertices,
                base_corners=base_c, base_edges=base_e, base_faces=base_f,
            )
            if err:
                return total_eval, err
            total_eval += est
            if total_eval > self.max_vertices:
                return total_eval, ("scene-wide evaluated modifier geometry (~%d vertices) exceeds the replay limit of %d"
                                    % (total_eval, self.max_vertices))
        return total_eval, None

    def _evaluated_scene_problem(self, override_obj=None, override_verts=None, override_mods=None,
                                 override_map=None, override_corners=None, override_topo=None,
                                 exclude_ptrs=None):
        """Conservative scene-wide evaluated vertex budget across all meshes and their modifier stacks."""
        _total, err = self._evaluated_scene_total(
            override_obj=override_obj, override_verts=override_verts,
            override_mods=override_mods, override_map=override_map,
            override_corners=override_corners, override_topo=override_topo,
            exclude_ptrs=exclude_ptrs,
        )
        return err

    def _growth_problem(self, op_id, params, target_active=None, target_selected=None, target_mode=None):
        """Why an operator would grow the scene past the vertex budget (an estimate made before it runs)."""
        total = self._mesh_vertices()
        active = target_active if target_active is not None else self._active()
        own = len(active.data.vertices) if active is not None and active.type == "MESH" and active.data else 0
        if target_selected is not None:
            selected_meshes = [
                o for o in (self._obj(n) for n in target_selected)
                if o is not None and o.type == "MESH" and o.data is not None
            ]
        else:
            selected_meshes = [
                o for o in self.scene.objects
                if o.type == "MESH" and o.data is not None and o.select_get(view_layer=self.view_layer)
            ]
        chosen = sum(len(o.data.vertices) for o in selected_meshes)
        in_edit = (target_mode == "EDIT") or (active is not None and getattr(active, "mode", "OBJECT") == "EDIT")
        edit_meshes = []
        if in_edit:
            seen_ptrs = set()
            for o in ([active] if (active is not None and active.type == "MESH" and active.data is not None) else []) + selected_meshes:
                ptr = self._pointer(o)
                if ptr not in seen_ptrs:
                    seen_ptrs.add(ptr)
                    edit_meshes.append(o)
        elif active is not None and active.type == "MESH" and active.data is not None:
            edit_meshes = [active]

        rna_defaults, rna_mins = self._op_rna_bounds(op_id)

        def num(key, default):
            value = params.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                raw = value
            elif key in rna_defaults:
                raw = rna_defaults[key]
            else:
                raw = self._OP_DEFAULT_OVERRIDES.get((op_id, key), default)
            min_bound = max(
                rp.OPERATOR_MINS.get((op_id, key), -10 ** 9),
                rna_mins.get(key, -10 ** 9),
            )
            return max(min_bound, raw) if min_bound > -10 ** 8 else raw

        added = 0
        prim_topo_add = None  # (add_v, add_e, add_f, add_c) for primitives added inside Edit Mode
        grows_active = False
        per_edit_added = {}
        if op_id == "mesh.subdivide":
            cuts = max(1, num("number_cuts", 1))
            mult = (cuts + 1) ** 2 - 1
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                eff_e = oe or 0
                eff_f = of or 0
                eff_c = oc or 0
                extra_ngon = max(0, eff_c - 4 * eff_f)
                topo_dv = eff_e * cuts + eff_f * (cuts ** 2) + extra_ngon * cuts
                dv = max(ov * mult, topo_dv)
                de = max(eff_e * cuts + 2 * eff_f * cuts * (cuts + 1) + extra_ngon * (cuts + 1), dv)
                df = eff_f * mult + extra_ngon * cuts
                dc = eff_c * mult
                per_edit_added[self._pointer(o)] = (dv, de, df, dc)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.primitive_uv_sphere_add":
            segs, rings = num("segments", 32), num("ring_count", 16)
            added = segs * rings
            prim_topo_add = (added, 2 * segs * rings, segs * rings, 4 * segs * rings)
            grows_active = in_edit
        elif op_id == "mesh.primitive_ico_sphere_add":
            sub = max(0, num("subdivisions", 2))
            faces = 20 * (4 ** sub)
            added = 10 * (4 ** sub) + 2
            prim_topo_add = (added, 30 * (4 ** sub), faces, 3 * faces)
            grows_active = in_edit
        elif op_id == "mesh.primitive_grid_add":
            xs, ys = num("x_subdivisions", 10), num("y_subdivisions", 10)
            added = xs * ys
            prim_topo_add = (added, 2 * xs * ys, xs * ys, 4 * xs * ys)
            grows_active = in_edit
        elif op_id in ("mesh.primitive_cylinder_add", "mesh.primitive_cone_add", "mesh.primitive_circle_add"):
            n = num("vertices", 32)
            added = 2 * n + 2
            # Component-wise upper bound covering both NGON and TRIANGLE_FAN caps: (2n+2, 5n, 3n, 10n).
            prim_topo_add = (added, 5 * n, 3 * n, 10 * n)
            grows_active = in_edit
        elif op_id == "mesh.primitive_torus_add":
            maj, mn = num("major_segments", 48), num("minor_segments", 12)
            added = maj * mn
            prim_topo_add = (added, 2 * maj * mn, maj * mn, 4 * maj * mn)
            grows_active = in_edit
        elif op_id in ("mesh.primitive_cube_add", "mesh.primitive_plane_add", "mesh.primitive_monkey_add"):
            if op_id == "mesh.primitive_monkey_add":
                added, prim_topo_add = 507, (507, 1005, 500, 1968)
            elif op_id == "mesh.primitive_plane_add":
                added, prim_topo_add = 4, (4, 4, 1, 4)
            else:
                added, prim_topo_add = 8, (8, 12, 6, 24)
            grows_active = in_edit
        elif op_id in ("object.duplicate", "object.duplicate_move"):
            added = chosen
            scene_eval, eval_err = self._evaluated_scene_total()
            if eval_err:
                return eval_err
            dup_eval = 0
            for o in selected_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                est, err = rp.estimate_modifier_vertices(ov, bs.read_modifiers(o, cap=None),
                                                         limit=self.max_vertices,
                                                         base_corners=oc, base_edges=oe, base_faces=of)
                if err:
                    return err
                dup_eval += est
            if scene_eval + dup_eval > self.max_vertices:
                return ("duplicating selected objects with modifiers would evaluate to ~%d vertices, "
                        "above the replay limit of %d" % (scene_eval + dup_eval, self.max_vertices))
        elif op_id == "object.join" and active is not None and active.type == "MESH" and active.data is not None:
            join_objs = []
            seen_j = set()
            for o in [active] + list(selected_meshes):
                ptr = self._pointer(o)
                if ptr not in seen_j:
                    seen_j.add(ptr)
                    join_objs.append(o)
            if len(join_objs) > 1:
                act_ptr = self._pointer(active)
                jv = je = jf = jc = 0
                has_e = has_f = has_c = True
                for o in join_objs:
                    ov, oe, of, oc = self._obj_topo(o)
                    jv += ov
                    if oe is None:
                        has_e = False
                    else:
                        je += oe
                    if of is None:
                        has_f = False
                    else:
                        jf += of
                    if oc is None:
                        has_c = False
                    else:
                        jc += oc
                exclude = {self._pointer(o) for o in join_objs if self._pointer(o) != act_ptr}
                ov_map = {}
                for sh in self._sharing_mesh(active):
                    sh_ptr = self._pointer(sh)
                    if sh_ptr in exclude:
                        continue
                    ov_map[sh_ptr] = (
                        jv,
                        je if has_e else None,
                        jf if has_f else None,
                        jc if has_c else None,
                        bs.read_modifiers(sh, cap=None),
                    )
                eval_err = self._evaluated_scene_problem(override_map=ov_map, exclude_ptrs=exclude)
                if eval_err:
                    return eval_err
        elif op_id == "mesh.symmetrize":
            # Blender bmo_symmetrize first bisects edges at the symmetry plane (up to +E intersection verts),
            # then mirrors retained geometry across the plane: V_after <= 2*V + E, E_after <= 3*E, F_after <= 2*F + E, C_after <= 2*C + 4*E.
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                eff_e, eff_f, eff_c = (oe or 0), (of or 0), (oc or 0)
                per_edit_added[self._pointer(o)] = (ov + eff_e, 2 * eff_e, eff_f + eff_e, eff_c + 4 * eff_e)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id in ("mesh.duplicate", "mesh.duplicate_move", "mesh.solidify",
                       "mesh.spin") or op_id.startswith("mesh.extrude"):
            default_steps = 12 if op_id == "mesh.spin" else 1
            steps_m = max(1, num("steps", default_steps))
            is_indiv_face = op_id.startswith("mesh.extrude") and ("faces" in op_id or "indiv" in op_id)
            pure_copy = op_id in ("mesh.duplicate", "mesh.duplicate_move")
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                eff_e, eff_f, eff_c = (oe or 0), (of or 0), (oc or 0)
                if is_indiv_face:
                    dv = max(eff_c, ov) * steps_m
                    de = max(eff_e * steps_m, 2 * dv)
                    df = max(eff_f * steps_m, dv)
                    dc = max(eff_c * steps_m, 4 * dv)
                elif pure_copy:
                    dv = ov * steps_m
                    de = eff_e * steps_m
                    df = eff_f * steps_m
                    dc = eff_c * steps_m
                else:
                    # Extrude / spin / solidify duplicates geometry AND connects side-wall edges/faces.
                    dv = ov * steps_m
                    de = (eff_e + ov) * steps_m
                    df = (eff_f + eff_e) * steps_m
                    dc = (eff_c + 4 * eff_e) * steps_m
                per_edit_added[self._pointer(o)] = (dv, de, df, dc)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.bevel":
            segs = max(1, num("segments", 1))
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                if oe is None or oc is None:
                    return "mesh.bevel requires edge/corner topology to bound evaluated geometry"
                target_v = max(ov * (2 * segs + 1), (2 * oe + oc) * ((segs + 1) ** 2))
                dv = max(0, target_v - ov)
                de = max(0, max(oe * (2 * segs + 1), 3 * target_v) - oe)
                df = max(0, max((of or 0) * (2 * segs + 1), 2 * target_v) - (of or 0))
                dc = max(0, max(oc * (2 * segs + 1), 6 * target_v) - oc)
                per_edit_added[self._pointer(o)] = (dv, de, df, dc)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.quads_convert_to_tris":
            for o in edit_meshes:
                _ov, oe, of, oc = self._obj_topo(o)
                if oe is None or of is None or oc is None:
                    return "mesh.quads_convert_to_tris requires full face/corner topology to bound evaluated geometry"
                new_tris = max(of, oc - 2 * of)
                df = max(0, new_tris - of)
                de = df
                dc = max(0, 3 * new_tris - oc)
                per_edit_added[self._pointer(o)] = (0, de, df, dc)
            added = 0
        elif op_id == "mesh.edge_face_add":
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                de = max(1, ov)
                df = max(1, (oe or 0) + ov)
                dc = max(3, 2 * ((oe or 0) + ov))
                per_edit_added[self._pointer(o)] = (0, de, df, dc)
            added = 0
        elif op_id == "mesh.poke":
            for o in edit_meshes:
                _ov, _oe, of, oc = self._obj_topo(o)
                eff_f, eff_c = (of or 0), (oc or 0)
                per_edit_added[self._pointer(o)] = (eff_f, eff_c, max(0, eff_c - eff_f), max(0, 3 * eff_c - eff_c))
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.inset":
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                dv = (oc or 0) or ov
                per_edit_added[self._pointer(o)] = (dv, 2 * dv, dv, 4 * dv)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.edge_split":
            # Additive bound: face-corner splitting (+C) and wire-edge endpoint separation (+2*E) can both occur.
            for o in edit_meshes:
                _ov, oe, _of, oc = self._obj_topo(o)
                dv = (oc or 0) + 2 * (oe or 0)
                per_edit_added[self._pointer(o)] = (dv, (oe or 0) + (oc or 0), 0, 0)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.fill_grid":
            for o in edit_meshes:
                bv = len(o.data.vertices)
                span = max(1, num("span", max(1, bv // 4)))
                other = max(span, (bv // 2) - span) if bv >= 2 * span + 2 else max(1, bv // 2)
                per_edit_added[self._pointer(o)] = (
                    (span + 1) * (other + 1),
                    2 * span * other + span + other,
                    span * other,
                    4 * span * other,
                )
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.bridge_edge_loops":
            cuts = max(0, num("number_cuts", 0))
            for o in edit_meshes:
                dv = len(o.data.vertices) * (cuts + 1)
                per_edit_added[self._pointer(o)] = (dv, 3 * dv, dv, 4 * dv)
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id == "mesh.separate":
            # Blender separates ALL selected editable meshes (even when called from Object Mode).
            # Under MATERIAL separation each face corner can split into a distinct object (up to +C vertices).
            sep_objs = []
            seen_s = set()
            for o in ([active] if (active is not None and active.type == "MESH" and active.data is not None) else []) + list(selected_meshes):
                ptr = self._pointer(o)
                if ptr not in seen_s:
                    seen_s.add(ptr)
                    sep_objs.append(o)
            sep_ov_map = {}
            sep_added = 0
            for o in sep_objs:
                ov, oe, of, oc = self._obj_topo(o)
                dv = max(ov, oc or 0)
                de = max(oe or 0, oc or 0)
                df = of or 0
                dc = oc or 0
                sep_added += dv
                sep_ov_map[self._pointer(o)] = (
                    ov + dv,
                    (oe or 0) + de,
                    (of or 0) + df,
                    (oc or 0) + dc,
                    bs.read_modifiers(o, cap=None),
                )
            if total + sep_added > self.max_vertices:
                return ("separating selected mesh(es) could grow the scene to about %d vertices, "
                        "above the replay limit of %d" % (total + sep_added, self.max_vertices))
            if sep_ov_map:
                eval_err = self._evaluated_scene_problem(override_map=sep_ov_map)
                if eval_err:
                    return eval_err
        elif op_id == "mesh.fill":
            # Euler planar triangulation upper bound (any number of holes): <= 3*V edges, <= 2*V triangles, <= 6*V corners.
            for o in edit_meshes:
                ov, _oe, _of, _oc = self._obj_topo(o)
                per_edit_added[self._pointer(o)] = (0, 3 * ov, 2 * ov, 6 * ov)
            added = 0
        elif op_id == "mesh.split":
            for o in edit_meshes:
                ov, oe, of, oc = self._obj_topo(o)
                per_edit_added[self._pointer(o)] = (ov, max(oe or 0, ov), max(of or 0, ov), max(oc or 0, 3 * ov))
            added = sum(v[0] for v in per_edit_added.values())
        elif op_id in ("object.modifier_apply", "object.modifier_add",
                       "object.modifier_move_up", "object.modifier_move_down", "object.modifier_move_to_index"):
            target_objs = []
            seen_m = set()
            candidates = ([active] if (active is not None and active.type == "MESH" and active.data is not None) else [])
            if bool(params.get("use_selected_objects")):
                candidates = candidates + list(selected_meshes)
            for o in candidates:
                ptr = self._pointer(o)
                if ptr not in seen_m:
                    seen_m.add(ptr)
                    target_objs.append(o)
            if target_objs:
                mod_ov_map = {}
                for o in target_objs:
                    ov, oe, of, oc = self._obj_topo(o)
                    cur_mods = list(bs.read_modifiers(o, cap=None))
                    if op_id == "object.modifier_add":
                        live_mods = list(getattr(o, "modifiers", None) or ())
                        insert_at = len(cur_mods)
                        while insert_at > 0:
                            pinned = bool((cur_mods[insert_at - 1].get("settings") or {}).get("use_pin_to_last"))
                            if not pinned and insert_at - 1 < len(live_mods):
                                pinned = bool(getattr(live_mods[insert_at - 1], "use_pin_to_last", False))
                            if not pinned:
                                break
                            insert_at -= 1
                        new_mod = {"name": "new", "type": params.get("type", "SUBSURF"), "settings": {}}
                        projected = cur_mods[:insert_at] + [new_mod] + cur_mods[insert_at:]
                    elif op_id == "object.modifier_apply":
                        mod_name = params.get("modifier")
                        idx = next((i for i, m in enumerate(cur_mods) if isinstance(m, dict) and m.get("name") == mod_name), None)
                        if idx is not None and idx > 0:
                            # Applying a non-first modifier bakes it into base mesh BEFORE preceding modifiers!
                            projected = [cur_mods[idx]] + cur_mods[:idx] + cur_mods[idx + 1:]
                        else:
                            projected = cur_mods
                    else:
                        mod_name = params.get("modifier")
                        idx = next((i for i, m in enumerate(cur_mods) if isinstance(m, dict) and m.get("name") == mod_name), None)
                        if idx is not None and len(cur_mods) > 1:
                            new_mods = list(cur_mods)
                            item = new_mods.pop(idx)
                            if op_id == "object.modifier_move_up":
                                dest = max(0, idx - 1)
                            elif op_id == "object.modifier_move_down":
                                dest = min(len(new_mods), idx + 1)
                            else:
                                dest = max(0, min(len(new_mods), num("index", 0)))
                            new_mods.insert(dest, item)
                            projected = new_mods
                        else:
                            projected = cur_mods
                    mod_ov_map[self._pointer(o)] = (ov, oe, of, oc, projected)
                stack_err = self._evaluated_scene_problem(override_map=mod_ov_map)
                if stack_err:
                    return stack_err
        if total + added > self.max_vertices:
            return ("this step would grow the scene to about %d mesh vertices, above the replay limit of %d"
                    % (total + added, self.max_vertices))
        if added > 0 and not grows_active and not per_edit_added:
            # Object Mode primitive creation adds new base vertices on top of the existing evaluated scene total!
            scene_eval, eval_err = self._evaluated_scene_total()
            if eval_err:
                return eval_err
            if scene_eval + added > self.max_vertices:
                return ("adding %d vertices in Object Mode would grow scene-wide evaluated geometry to ~%d vertices, "
                        "above the replay limit of %d" % (added, scene_eval + added, self.max_vertices))
        if per_edit_added:
            ov_map = {}
            for o in edit_meshes:
                ptr = self._pointer(o)
                if ptr not in per_edit_added:
                    continue
                ov, oe, of, oc = self._obj_topo(o)
                delta = per_edit_added[ptr]
                if isinstance(delta, tuple):
                    dv, de, df, dc = delta
                    pv, pe, pf, pc = ov + dv, (oe or 0) + de, (of or 0) + df, (oc or 0) + dc
                else:
                    pv = ov + delta
                    pe = None if oe is None else max(oe + 2 * delta, 3 * pv)
                    pf = None if of is None else max(of + delta, 2 * pv)
                    pc = None if oc is None else max(oc + 4 * delta, 6 * pv)
                # Project in-place mesh edits onto every scene object sharing o.data (with each object's own modifiers).
                for sh in self._sharing_mesh(o):
                    ov_map[self._pointer(sh)] = (pv, pe, pf, pc, bs.read_modifiers(sh, cap=None))
            eval_err = self._evaluated_scene_problem(override_map=ov_map)
            if eval_err:
                return eval_err
        elif grows_active and added > 0 and active is not None and active.type == "MESH":
            av, ae, af, ac = self._obj_topo(active)
            if prim_topo_add is not None:
                pv_a, pe_a, pf_a, pc_a = prim_topo_add
                pv, pe, pf, pc = av + pv_a, (ae or 0) + pe_a, (af or 0) + pf_a, (ac or 0) + pc_a
            else:
                pv = own + added
                pe = None if ae is None else max(ae + 2 * added, 3 * pv)
                pf = None if af is None else max(af + added, 2 * pv)
                pc = None if ac is None else max(ac + 4 * added, 6 * pv)
            ov_map = {
                self._pointer(sh): (pv, pe, pf, pc, bs.read_modifiers(sh, cap=None))
                for sh in self._sharing_mesh(active)
            }
            eval_err = self._evaluated_scene_problem(override_map=ov_map)
            if eval_err:
                return eval_err
        return None

    def _check_isolation(self):
        """Stop when an object in the replay scene is linked into another scene or shares datablocks outside it.

        A replay must never change the user's own objects. Sharing is checked
        before and after replayed operators and before destructive scene edits.
        """
        scene_ptr = self._pointer(self.scene)
        inside = {self._pointer(o) for o in self.scene.objects}
        owned_data = {}
        owned_mats = {}
        for obj in self.scene.objects:
            users_scene = getattr(obj, "users_scene", None)
            if users_scene is not None:
                for sc in users_scene:
                    if self._pointer(sc) != scene_ptr:
                        raise ReplayAbort("%s is also linked into scene %s; the replay stopped before it could change it"
                                          % (self.recorded_name(obj), getattr(sc, "name", "another")))
            data = getattr(obj, "data", None)
            if data is not None:
                owned_data[self._pointer(data)] = obj
            for slot in getattr(obj, "material_slots", ()) or ():
                mat = getattr(slot, "material", None)
                if mat is not None:
                    owned_mats[self._pointer(mat)] = obj
        # Also scan other scenes in bpy.data.scenes in case users_scene is absent (e.g. stand-in bpy).
        for sc in getattr(self.bpy.data, "scenes", ()) or ():
            if self._pointer(sc) == scene_ptr:
                continue
            for obj in getattr(sc, "objects", ()) or ():
                if self._pointer(obj) in inside:
                    raise ReplayAbort("%s is also linked into scene %s; the replay stopped before it could change it"
                                      % (self.recorded_name(obj), getattr(sc, "name", "another")))
        if not owned_data and not owned_mats:
            return
        for obj in self.bpy.data.objects:
            if self._pointer(obj) in inside:
                continue
            data = getattr(obj, "data", None)
            if data is not None and self._pointer(data) in owned_data:
                raise ReplayAbort("%s shares its data with %s outside the replay scene; the replay stopped before "
                                  "it could change it" % (self.recorded_name(owned_data[self._pointer(data)]), obj.name))
            for slot in getattr(obj, "material_slots", ()) or ():
                mat = getattr(slot, "material", None)
                if mat is not None and self._pointer(mat) in owned_mats:
                    raise ReplayAbort("%s shares material %s with %s outside the replay scene; the replay stopped "
                                      "before it could change it"
                                      % (self.recorded_name(owned_mats[self._pointer(mat)]),
                                         getattr(mat, "name", "?"), obj.name))

    def _check_budget(self):
        self._sync_edit_meshes()
        total = self._mesh_vertices()
        if total > self.max_vertices:
            raise ReplayAbort("the replayed scene has %d mesh vertices, above the replay limit of %d"
                              % (total, self.max_vertices))
        eval_err = self._evaluated_scene_problem()
        if eval_err:
            raise ReplayAbort(eval_err)

    def run(self, until_step=None):
        """Replay up to until_step (inclusive; None for everything). Returns (rows, summary)."""
        result = rp.plan(self.session.events, until_step)
        start = result.start or rp.plan(self.session.events).start
        if start is None:
            raise rp.ReplayRefused("the session has no snapshot to start from")
        self._prepare_scene()
        aborted = None
        started = False
        for step in result.steps:
            if not started:
                if step is result.start:
                    started = True
                    try:
                        self._safe_start(step)
                    except ReplayAbort as exc:
                        aborted = str(exc)
                        self._row(step, rp.DIVERGED, "aborted", reason=aborted)
                        break
                else:
                    self._row(step, rp.OK, "noop", notes="before the start snapshot")
                continue
            try:
                self._dispatch(step)
                self._check_budget()
            except ReplayAbort as exc:
                aborted = str(exc)
                self._row(step, rp.DIVERGED, "aborted", reason=aborted)
                break
            except ReplayError as exc:
                self._row(step, rp.DIVERGED, "failed", reason=str(exc))
            except (RuntimeError, TypeError, ValueError, KeyError, AttributeError, ReferenceError) as exc:
                self._row(step, rp.DIVERGED, "failed", reason=_short(exc))
        if not started:
            # Scrubbing to a step before the start snapshot shows the start state.
            try:
                self._safe_start(start, notes=["the session starts at step %d; shown for step %s"
                                               % (start["seq"], until_step)])
            except ReplayAbort as exc:
                aborted = str(exc)
                self._row(start, rp.DIVERGED, "aborted", reason=aborted)
        final = self.scene_digest()
        last_snapshot = next((r for r in reversed(self.rows) if isinstance(r.get("snapshot"), dict)), None)
        summary = rp.summarize(
            self.rows, session=self.session.name, format_version=self.session.format_version,
            until_step=until_step, last_seq=result.last_seq, start_seq=start["seq"],
            target=self.target, scene=self.scene.name, final_scene_digest=final,
            last_snapshot_seq=last_snapshot["seq"] if last_snapshot else None,
            last_snapshot_recorded_digest=last_snapshot["snapshot"]["recorded_digest"] if last_snapshot else None,
            final_matches_last_snapshot=(final == last_snapshot["snapshot"]["recorded_digest"]
                                         if last_snapshot else None),
            blender=getattr(self.bpy.app, "version_string", None), aborted=aborted)
        return self.rows, summary

    def _safe_start(self, step, notes=None):
        try:
            self._start(step, notes)
        except ReplayAbort:
            raise
        except (ReplayError, rp.ReplayRefused) as exc:
            self._row(step, rp.DIVERGED, "start_state", reason=str(exc))
        except (RuntimeError, TypeError, ValueError, KeyError, AttributeError, ReferenceError) as exc:
            self._row(step, rp.DIVERGED, "start_state", reason=_short(exc))

    def _dispatch(self, step):
        kind = step["kind"]
        if kind == "operator":
            self._operator(step)
        elif kind == "state":
            self._state(step)
        elif kind == "snapshot":
            self._compare_snapshot(step)
        elif kind == "history":
            self._row(step, rp.OK, "noop", notes="its effect is replayed from the scene events recorded after it")
        elif kind == "marker":
            self._row(step, rp.OK, "noop")
        else:
            self._row(step, rp.SKIPPED, "skip", skip_class="unknown_event", reason="unknown event type")


def _brief(value):
    text = str(value)
    return text if len(text) <= 120 else text[:117] + "..."


def replay_session(bpy, session, until_step=None, target="current", scene_name=None, report_path=None,
                   rebuild=True, max_vertices=rp.MAX_REPLAY_VERTICES):
    """Replay a session (a folder path or a replay.Session) and return the BlenderReplayer.

    The replayer holds ``rows``, ``summary``, ``scene`` and the recorded-name
    map (``recorded_name()``, ``object_for()``). When report_path is given the
    report is written there (never inside the session folder).
    """
    if not isinstance(session, rp.Session):
        session = rp.Session.load(session)
    if report_path:
        rp.preflight_report_path(report_path, session.path)
    # Refuse duplicate object names in the start snapshot or later live additions/renames before mutating any scene (F11).
    start_step = rp.plan(session.events).start
    live_names = set()
    start_seq = None
    if start_step is not None:
        start_seq = start_step["seq"]
        doc = session.snapshot(start_step["data"].get("file"))
        for entry in doc.get("objects") or ():
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                if entry["name"] in live_names:
                    raise rp.ReplayRefused(
                        "start snapshot contains duplicate object name %r; replay cannot bind objects unambiguously"
                        % (entry["name"],))
                live_names.add(entry["name"])
    for ev in session.events:
        seq = ev.get("seq")
        if until_step is not None and isinstance(seq, int) and seq > until_step:
            break
        if start_seq is not None and isinstance(seq, int) and seq <= start_seq:
            continue
        etype = ev.get("type")
        edata = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if etype == "object_removed":
            live_names.discard(edata.get("object"))
        elif etype == "object_renamed":
            old, new = edata.get("from"), edata.get("to")
            if isinstance(old, str) and isinstance(new, str) and old != new:
                if old in live_names and new in live_names:
                    raise rp.ReplayRefused(
                        "event %s renames %r to %r, colliding with another live object" % (seq, old, new))
                live_names.discard(old)
                live_names.add(new)
        elif etype == "object_added":
            ename = edata.get("object")
            if isinstance(ename, str):
                if ename in live_names:
                    raise rp.ReplayRefused(
                        "event %s adds duplicate live object name %r; replay cannot bind objects unambiguously"
                        % (seq, ename))
                live_names.add(ename)
    replayer = BlenderReplayer(bpy, session, target=target, scene_name=scene_name, rebuild=rebuild,
                               max_vertices=max_vertices)
    try:
        rows, summary = replayer.run(until_step)
    except rp.ReplayRefused as exc:
        if replayer.mutated:
            raise rp.ReplayPostMutationError(str(exc)) from exc
        raise
    replayer.summary = summary
    if report_path:
        try:
            summary["report"] = str(rp.write_report(report_path, rows, summary, session.path))
        except rp.ReplayRefused as exc:
            raise rp.ReplayReportError(str(exc)) from exc
    return replayer

