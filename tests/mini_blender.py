"""A small stand-in for the parts of Blender the replay touches. It is NOT Blender.

It lets the replay executor (tessera_recorder/replay_blender.py) and the
recording side of format 2 run in plain pytest: meshes with foreach_get /
foreach_set and float32 coordinates, objects, modifiers with RNA property
descriptions, scenes, view layers, per-layer selection, Edit Mode, and a few
operators (cube add, translate, extrude, modifier add, mode switches, select
all) whose results are deterministic, so a recorded session can be replayed and
compared digest for digest.

What it cannot show: real Blender's operator behaviour, context rules and
RNA quirks. Those are covered by tests/e2e_replay_check.py in real Blender.
"""
from __future__ import annotations

import itertools
import types
from array import array
from contextlib import contextmanager

_pointers = itertools.count(0x10000, 0x10)


# ------------------------------------------------------------------- RNA

class Prop:
    def __init__(self, identifier, type="FLOAT", default=None, array_length=0, is_readonly=False,
                 is_enum_flag=False, fixed_type=None):
        self.identifier, self.type, self.default = identifier, type, default
        self.array_length, self.is_readonly, self.is_enum_flag = array_length, is_readonly, is_enum_flag
        self.fixed_type = fixed_type


class Props(list):
    def get(self, key):
        return next((p for p in self if p.identifier == key), None)


class Struct:
    def __init__(self, identifier, props=()):
        self.identifier = identifier
        self.properties = Props([Prop("rna_type", "POINTER", is_readonly=True)] + list(props))


OBJECT_STRUCT = Struct("Object")


# ------------------------------------------------------------------ meshes

class _Items:
    """vertices / edges / loops / polygons of a Mesh, with foreach_get and foreach_set."""

    FIELDS = {
        "vertices": {"co": ("co", 3), "select": ("sel_v", 1)},
        "edges": {"vertices": ("edge_v", 2), "select": ("sel_e", 1)},
        "loops": {"vertex_index": ("loop_v", 1), "edge_index": ("loop_e", 1)},
        "polygons": {"loop_start": ("poly_start", 1), "loop_total": ("poly_total", 1), "select": ("sel_f", 1)},
    }

    def __init__(self, mesh, kind):
        self.mesh, self.kind = mesh, kind

    def __len__(self):
        m = self.mesh
        return {"vertices": len(m.co) // 3, "edges": len(m.edge_v) // 2, "loops": len(m.loop_v),
                "polygons": len(m.poly_start)}[self.kind]

    def add(self, count):
        m = self.mesh
        if self.kind == "vertices":
            m.co.extend([0.0] * 3 * count)
            m.sel_v.extend([False] * count)
        elif self.kind == "edges":
            m.edge_v.extend([0, 0] * count)
            m.sel_e.extend([False] * count)
        elif self.kind == "loops":
            m.loop_v.extend([0] * count)
            m.loop_e.extend([0] * count)
        else:
            m.poly_start.extend([0] * count)
            m.poly_total.extend([0] * count)
            m.sel_f.extend([False] * count)

    def _field(self, attr):
        try:
            return self.FIELDS[self.kind][attr]
        except KeyError:
            raise AttributeError("%s has no attribute %s" % (self.kind, attr)) from None

    def foreach_get(self, attr, seq):
        name, width = self._field(attr)
        values = getattr(self.mesh, name)
        if len(seq) != len(values):
            raise RuntimeError("foreach_get: sequence length mismatch")
        if isinstance(seq, array):
            seq[:] = array(seq.typecode, [float(v) if seq.typecode == "f" else int(v) for v in values])
        else:
            seq[:] = list(values)

    def foreach_set(self, attr, seq):
        name, width = self._field(attr)
        if (self.kind, attr) == ("polygons", "loop_total"):
            raise AttributeError("bpy_struct: attribute \"loop_total\" from \"MeshPolygon\" is read-only")
        current = getattr(self.mesh, name)
        if len(seq) != len(current):
            raise RuntimeError("foreach_set: sequence length mismatch")
        if isinstance(current, array):
            setattr(self.mesh, name, array(current.typecode, [float(v) for v in seq]))
        elif name.startswith("sel_"):
            setattr(self.mesh, name, [bool(v) for v in seq])
        else:
            setattr(self.mesh, name, [int(v) for v in seq])


class Mesh:
    def __init__(self, data, name):
        self._data = data
        self.name = name
        self.materials = []
        self._pointer = next(_pointers)
        self.clear_geometry()
        self.vertices = _Items(self, "vertices")
        self.edges = _Items(self, "edges")
        self.loops = _Items(self, "loops")
        self.polygons = _Items(self, "polygons")

    def as_pointer(self):
        return self._pointer

    @property
    def users(self):
        return sum(1 for o in self._data.objects if o.data is self)

    def clear_geometry(self):
        self.co = array("f")
        self.edge_v, self.loop_v, self.loop_e = [], [], []
        self.poly_start, self.poly_total = [], []
        self.sel_v, self.sel_e, self.sel_f = [], [], []

    def update(self, calc_edges=False):
        starts = self.poly_start
        self.poly_total = [(starts[i + 1] if i + 1 < len(starts) else len(self.loop_v)) - s
                           for i, s in enumerate(starts)]
        if calc_edges:
            self._derive_edges()

    def faces(self):
        return [self.loop_v[s:s + n] for s, n in zip(self.poly_start, self.poly_total)]

    def _derive_edges(self):
        seen, edges = {}, []
        for face in self.faces():
            for i, a in enumerate(face):
                b = face[(i + 1) % len(face)]
                key = (min(a, b), max(a, b))
                if key not in seen:
                    seen[key] = len(edges)
                    edges.append(key)
        self.edge_v = [v for pair in edges for v in pair]
        self.sel_e = [self.sel_v[a] and self.sel_v[b] for a, b in edges]
        self.loop_e = []
        for face in self.faces():
            for i, a in enumerate(face):
                b = face[(i + 1) % len(face)]
                self.loop_e.append(seen[(min(a, b), max(a, b))])

    def from_pydata(self, vertices, edges, faces):
        self.clear_geometry()
        self.co = array("f", [float(c) for v in vertices for c in v])
        self.sel_v = [False] * len(vertices)
        for face in faces:
            self.poly_start.append(len(self.loop_v))
            self.loop_v.extend(int(i) for i in face)
        self.sel_f = [False] * len(faces)
        self.update(calc_edges=True)

    def update_select_from_verts(self):
        self.sel_e = [self.sel_v[a] and self.sel_v[b] for a, b in zip(self.edge_v[::2], self.edge_v[1::2])]
        self.sel_f = [all(self.sel_v[v] for v in face) for face in self.faces()]


def cube_geometry(size=2.0):
    h = size / 2.0
    verts = [(-h, -h, -h), (-h, -h, h), (-h, h, -h), (-h, h, h), (h, -h, -h), (h, -h, h), (h, h, -h), (h, h, h)]
    faces = [(0, 1, 3, 2), (2, 3, 7, 6), (6, 7, 5, 4), (4, 5, 1, 0), (2, 6, 4, 0), (7, 3, 1, 5)]
    return verts, faces


# --------------------------------------------------------------- modifiers

MODIFIER_TYPES = {
    "SUBSURF": ("Subdivision", [Prop("levels", "INT", 1), Prop("render_levels", "INT", 2),
                                Prop("quality", "INT", 3), Prop("show_viewport", "BOOLEAN", True)]),
    "MIRROR": ("Mirror", [Prop("use_axis", "BOOLEAN", [True, False, False], array_length=3),
                          Prop("mirror_object", "POINTER", None, fixed_type=OBJECT_STRUCT),
                          Prop("show_viewport", "BOOLEAN", True)]),
    "BEVEL": ("Bevel", [Prop("width", "FLOAT", 0.1), Prop("segments", "INT", 1),
                        Prop("show_viewport", "BOOLEAN", True)]),
}


class Modifier:
    def __init__(self, name, kind):
        if kind not in MODIFIER_TYPES:
            raise TypeError("unknown modifier type %r" % kind)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "type", kind)
        props = [Prop("name", "STRING"), Prop("type", "ENUM", is_readonly=True),
                 Prop("persistent_uid", "INT", is_readonly=True)] + MODIFIER_TYPES[kind][1]
        object.__setattr__(self, "bl_rna", Struct("Modifier", props))
        for prop in MODIFIER_TYPES[kind][1]:
            default = prop.default
            object.__setattr__(self, prop.identifier, list(default) if isinstance(default, list) else default)

    def __setattr__(self, key, value):
        prop = self.bl_rna.properties.get(key)
        if prop is None or prop.is_readonly:
            raise AttributeError("cannot set %s" % key)
        if prop.array_length:
            value = list(value)
            if len(value) != prop.array_length:
                raise ValueError("wrong length")
        object.__setattr__(self, key, value)


class Modifiers(list):
    def new(self, name, type):
        if self.get(name) is not None:
            index = 1
            while self.get("%s.%03d" % (name, index)) is not None:
                index += 1
            name = "%s.%03d" % (name, index)
        mod = Modifier(name, type)
        self.append(mod)
        return mod

    def get(self, name):
        return next((m for m in self if m.name == name), None)

    def move(self, src, dst):
        self.insert(dst, self.pop(src))


# ----------------------------------------------------------------- objects

class Object:
    def __init__(self, data_api, name, data):
        self._data_api = data_api
        self.name = name
        self.data = data
        self.type = "EMPTY" if data is None else getattr(data, "kind", "MESH")
        self.parent = None
        self.mode = "OBJECT"
        self.location = [0.0, 0.0, 0.0]
        self.rotation_mode = "XYZ"
        self.rotation_euler = [0.0, 0.0, 0.0]
        self.rotation_quaternion = [1.0, 0.0, 0.0, 0.0]
        self.rotation_axis_angle = [0.0, 0.0, 1.0, 0.0]
        self.scale = [1.0, 1.0, 1.0]
        self.dimensions = [2.0, 2.0, 2.0]
        self.modifiers = Modifiers()
        self._selected = set()
        self._pointer = next(_pointers)
        self.session_uid = self._pointer

    def __setattr__(self, key, value):
        if key in ("location", "scale", "rotation_euler", "rotation_quaternion", "rotation_axis_angle"):
            value = [float(v) for v in array("f", [float(v) for v in value])]  # float32 like Blender
        object.__setattr__(self, key, value)

    def as_pointer(self):
        return self._pointer

    @property
    def material_slots(self):
        mats = getattr(self.data, "materials", None) or []
        return [types.SimpleNamespace(material=m) for m in mats]

    @property
    def users_scene(self):
        return [s for s in self._data_api.scenes if self in s.collection.objects]

    @property
    def users_collection(self):
        return [s.collection for s in self.users_scene]

    def select_get(self, view_layer=None):
        layer = view_layer or self._data_api.context.view_layer
        return id(layer) in self._selected

    def select_set(self, state, view_layer=None):
        layer = view_layer or self._data_api.context.view_layer
        (self._selected.add if state else self._selected.discard)(id(layer))

    def update_from_editmode(self):
        return True


class _Named(list):
    def get(self, name):
        return next((item for item in self if item.name == name), None)


class Collection:
    def __init__(self):
        self.objects = _Linked()


class _Linked(_Named):
    def link(self, obj):
        if obj in self:
            raise RuntimeError("already linked")
        self.append(obj)

    def unlink(self, obj):
        self.remove(obj)


class LayerObjects:
    def __init__(self, layer):
        self._layer = layer

    def __iter__(self):
        return iter(self._layer.scene.objects)

    def __len__(self):
        return len(self._layer.scene.objects)

    @property
    def active(self):
        active = self._layer._active
        return active if active is not None and active in self._layer.scene.objects else None

    @active.setter
    def active(self, obj):
        self._layer._active = obj


class ViewLayer:
    def __init__(self, scene):
        self.scene = scene
        self._active = None
        self.objects = LayerObjects(self)


class Scene:
    def __init__(self, name):
        self.name = name
        self.collection = Collection()
        self.view_layers = [ViewLayer(self)]
        self.tool_settings = types.SimpleNamespace(mesh_select_mode=(True, False, False))
        self.frame_current = 1
        self._props = {}

    @property
    def objects(self):
        return _Named(self.collection.objects)

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __setitem__(self, key, value):
        self._props[key] = value

    def __getitem__(self, key):
        return self._props[key]

    def user_of_id(self, other):
        return 0


# -------------------------------------------------------------------- data

def _unique(existing, name):
    names = {item.name for item in existing}
    if name not in names:
        return name
    index = 1
    while "%s.%03d" % (name, index) in names:
        index += 1
    return "%s.%03d" % (name, index)


class _IdCollection(_Named):
    def __init__(self, api, factory):
        super().__init__()
        self._api, self._factory = api, factory

    def new(self, name, *args, **kw):
        item = self._factory(self._api, _unique(self, name), *args, **kw)
        self.append(item)
        return item


class Objects(_IdCollection):
    def remove(self, obj, do_unlink=True):
        for scene in self._api.scenes:
            if obj in scene.collection.objects:
                scene.collection.objects.unlink(obj)
        list.remove(self, obj)


class Meshes(_IdCollection):
    def remove(self, mesh):
        list.remove(self, mesh)


class Data:
    def __init__(self):
        self.context = None
        self.objects = Objects(self, Object)
        self.meshes = Meshes(self, Mesh)
        self.materials = _IdCollection(self, lambda api, name: types.SimpleNamespace(name=name))
        self.scenes = _IdCollection(self, lambda api, name: Scene(name))
        self.cameras = _IdCollection(self, lambda api, name: types.SimpleNamespace(name=name, kind="CAMERA"))
        self.lights = _IdCollection(self, lambda api, name, type="POINT": types.SimpleNamespace(name=name,
                                                                                               kind="LIGHT"))


class Context:
    def __init__(self, data, scene):
        self.scene = scene
        self.view_layer = scene.view_layers[0]
        self.window = None
        self.window_manager = types.SimpleNamespace(windows=[], operators=[])
        self._data = data

    @contextmanager
    def temp_override(self, **overrides):
        saved = {key: getattr(self, key, None) for key in overrides}
        for key, value in overrides.items():
            setattr(self, key, value)
        try:
            yield
        finally:
            for key, value in saved.items():
                setattr(self, key, value)


# --------------------------------------------------------------- operators

class Operator:
    def __init__(self, bpy, op_id, props, function, poll=None):
        self.bpy, self.op_id, self.function = bpy, op_id, function
        self.struct = Struct(op_id.upper().replace(".", "_OT_"), props)
        self._poll = poll

    def get_rna_type(self):
        return self.struct

    def poll(self):
        return self._poll(self.bpy.context) if self._poll else True

    def __call__(self, *args, **kwargs):
        values = {}
        for prop in self.struct.properties:
            if prop.identifier != "rna_type":
                values[prop.identifier] = prop.default
        for key, value in kwargs.items():
            prop = self.struct.properties.get(key)
            if prop is None or key == "rna_type":
                raise TypeError('Converting py args to operator properties: keyword "%s" unrecognized' % key)
            if prop.type == "POINTER":
                if not isinstance(value, dict):
                    raise TypeError("%s expected a dict" % key)
                for sub in value:
                    if prop.fixed_type.properties.get(sub) is None:
                        raise TypeError('keyword "%s" unrecognized' % sub)
            values[key] = value
        if not self.poll():
            raise RuntimeError("Operator bpy.ops.%s.poll() failed, context is incorrect" % self.op_id)
        result = self.function(self.bpy, **values)
        if self.bpy.record_ui:
            params = {k: (sorted(v) if isinstance(v, set) else list(v) if isinstance(v, tuple) else v)
                      for k, v in kwargs.items()}
            self.bpy.context.window_manager.operators.append(
                {"key": next(_pointers), "id": self.op_id, "name": self.op_id, "params": params})
        return result


def _active(bpy):
    return bpy.context.view_layer.objects.active


def _op_mode_set(bpy, mode="OBJECT", toggle=False):
    obj = _active(bpy)
    if obj is None:
        raise RuntimeError("no active object")
    obj.mode = mode
    return {"FINISHED"}


def _op_editmode_toggle(bpy):
    obj = _active(bpy)
    obj.mode = "OBJECT" if obj.mode == "EDIT" else "EDIT"
    return {"FINISHED"}


def _op_cube_add(bpy, size=2.0, location=(0.0, 0.0, 0.0), calc_uvs=True):
    context = bpy.context
    verts, faces = cube_geometry(size)
    mesh = bpy.data.meshes.new("Cube")
    mesh.from_pydata(verts, [], faces)
    obj = bpy.data.objects.new("Cube", mesh)
    context.scene.collection.objects.link(obj)
    for other in context.scene.objects:
        other.select_set(False, view_layer=context.view_layer)
    obj.select_set(True, view_layer=context.view_layer)
    context.view_layer.objects.active = obj
    obj.location = location
    return {"FINISHED"}


def _op_translate(bpy, value=(0.0, 0.0, 0.0), orient_type="GLOBAL", constraint_axis=(False, False, False)):
    context = bpy.context
    active = _active(bpy)
    if active is not None and active.mode == "EDIT":
        mesh = active.data
        co = list(mesh.co)
        for index, selected in enumerate(mesh.sel_v):
            if selected:
                for axis in range(3):
                    co[3 * index + axis] = co[3 * index + axis] + value[axis]
        mesh.co = array("f", co)
        return {"FINISHED"}
    for obj in context.scene.objects:
        if obj.select_get(view_layer=context.view_layer):
            obj.location = [a + b for a, b in zip(obj.location, value)]
    return {"FINISHED"}


def _op_modifier_add(bpy, type="SUBSURF"):
    obj = _active(bpy)
    obj.modifiers.new(MODIFIER_TYPES[type][0], type)
    return {"FINISHED"}


def _op_object_select_all(bpy, action="TOGGLE"):
    context = bpy.context
    objects = context.scene.objects
    state = {"SELECT": True, "DESELECT": False}.get(action)
    if state is None:
        state = not any(o.select_get(view_layer=context.view_layer) for o in objects)
    for obj in objects:
        obj.select_set(state, view_layer=context.view_layer)
    return {"FINISHED"}


def _op_mesh_select_all(bpy, action="TOGGLE"):
    mesh = _active(bpy).data
    state = {"SELECT": True, "DESELECT": False}.get(action, not any(mesh.sel_v))
    mesh.sel_v = [state] * len(mesh.sel_v)
    mesh.update_select_from_verts()
    return {"FINISHED"}


def _op_extrude_region_move(bpy, MESH_OT_extrude_region=None, TRANSFORM_OT_translate=None):
    """Extrude every selected face along value (simplified, deterministic)."""
    obj = _active(bpy)
    mesh = obj.data
    value = (TRANSFORM_OT_translate or {}).get("value") or (0.0, 0.0, 0.0)
    coords = [list(mesh.co[i:i + 3]) for i in range(0, len(mesh.co), 3)]
    faces = mesh.faces()
    selected = [i for i, flag in enumerate(mesh.sel_f) if flag]
    if not selected:
        return {"CANCELLED"}
    new_faces = [list(f) for f in faces]
    new_selected = []
    for index in selected:
        face = faces[index]
        mapping = {}
        for v in face:
            mapping[v] = len(coords)
            coords.append([coords[v][a] + value[a] for a in range(3)])
        for i, a in enumerate(face):
            b = face[(i + 1) % len(face)]
            new_faces.append([a, b, mapping[b], mapping[a]])
        new_faces[index] = [mapping[v] for v in face]
        new_selected.extend(mapping.values())
    mesh.from_pydata(coords, [], new_faces)
    mesh.sel_v = [i in new_selected for i in range(len(coords))]
    mesh.update_select_from_verts()
    return {"FINISHED"}


def _in_edit(context):
    obj = context.view_layer.objects.active
    return obj is not None and obj.mode == "EDIT"


def _in_object(context):
    obj = context.view_layer.objects.active
    return obj is None or obj.mode == "OBJECT"


def make(scene_name="Scene"):
    """A fresh stand-in bpy module."""
    bpy = types.ModuleType("bpy")
    bpy.data = Data()
    scene = bpy.data.scenes.new(scene_name)
    bpy.context = Context(bpy.data, scene)
    bpy.data.context = bpy.context
    bpy.app = types.SimpleNamespace(version=(4, 2, 0), version_string="4.2.0 (stand-in)", background=True,
                                    tempdir="")
    bpy.record_ui = False
    translate_props = [Prop("value", "FLOAT", (0.0, 0.0, 0.0), array_length=3),
                       Prop("orient_type", "ENUM", "GLOBAL"),
                       Prop("constraint_axis", "BOOLEAN", (False, False, False), array_length=3)]
    ops = {
        "object.mode_set": ([Prop("mode", "ENUM", "OBJECT"), Prop("toggle", "BOOLEAN", False)], _op_mode_set,
                            lambda c: c.view_layer.objects.active is not None),
        "object.editmode_toggle": ([], _op_editmode_toggle, lambda c: c.view_layer.objects.active is not None),
        "mesh.primitive_cube_add": ([Prop("size", "FLOAT", 2.0), Prop("location", "FLOAT", (0.0, 0.0, 0.0),
                                                                     array_length=3),
                                     Prop("calc_uvs", "BOOLEAN", True)], _op_cube_add, _in_object),
        "transform.translate": (translate_props, _op_translate, None),
        "object.modifier_add": ([Prop("type", "ENUM", "SUBSURF")], _op_modifier_add,
                                lambda c: c.view_layer.objects.active is not None),
        "object.select_all": ([Prop("action", "ENUM", "TOGGLE")], _op_object_select_all, _in_object),
        "mesh.select_all": ([Prop("action", "ENUM", "TOGGLE")], _op_mesh_select_all, _in_edit),
        "mesh.extrude_region_move": (
            # Blender 5.0 reports a macro's sub-operator pointers as read-only (real-Blender probe, 3 Dec 2026).
            [Prop("MESH_OT_extrude_region", "POINTER", is_readonly=True,
                  fixed_type=Struct("MESH_OT_extrude_region", [Prop("use_normal_flip", "BOOLEAN", False)])),
             Prop("TRANSFORM_OT_translate", "POINTER", is_readonly=True,
                  fixed_type=Struct("TRANSFORM_OT_translate", translate_props))],
            _op_extrude_region_move, _in_edit),
    }
    bpy.ops = types.SimpleNamespace()
    for op_id, (props, function, poll) in ops.items():
        module, _, name = op_id.partition(".")
        if not hasattr(bpy.ops, module):
            setattr(bpy.ops, module, types.SimpleNamespace())
        setattr(getattr(bpy.ops, module), name, Operator(bpy, op_id, props, function, poll))
    return bpy


def ui(bpy, op_id, **kwargs):
    """Run an operator as if from Blender's interface (it lands in the operator history)."""
    module, _, name = op_id.partition(".")
    bpy.record_ui = True
    try:
        return getattr(getattr(bpy.ops, module), name)("EXEC_DEFAULT", **kwargs)
    finally:
        bpy.record_ui = False
