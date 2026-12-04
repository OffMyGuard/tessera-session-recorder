"""A minimal stand-in for Blender's bpy module, enough to run the add-on code.

It is not Blender. It lets the add-on's Python (registration, the timer,
handlers, the panel's draw code, scene reading) run in plain pytest so that
mistakes show up before the real-Blender check in tests/blender_e2e.py.
"""
import itertools
import types
from array import array

_uid = itertools.count(1)
_pointer = itertools.count(0x10000, 0x100)


class Prop:
    def __init__(self, kind, **kw):
        self.kind = kind
        self.kw = kw


def _prop(kind):
    return lambda **kw: Prop(kind, **kw)


class _Base:
    pass


class Operator(_Base):
    def report(self, level, message):
        self.reports = getattr(self, "reports", []) + [(set(level), message)]


class Panel(_Base):
    pass


class AddonPreferences(_Base):
    pass


class WindowManager(dict):
    """Item access stands in for ID properties (wm["name"] = value)."""

    def __init__(self):
        super().__init__()
        self.operators = []
        self.windows = []
        self.file_selects = []

    def fileselect_add(self, operator):
        self.file_selects.append(operator)


class Header:
    draw_funcs = []

    @classmethod
    def append(cls, func):
        cls.draw_funcs.append(func)

    @classmethod
    def remove(cls, func):
        cls.draw_funcs.remove(func)


class _Collection:
    """Stands in for a bpy_prop_collection with foreach_get."""

    def __init__(self, owner, kind):
        self.owner, self.kind = owner, kind

    def __len__(self):
        mesh = self.owner
        if self.kind == "vertices":
            return len(mesh.verts)
        if self.kind == "edges":
            return len(mesh.edge_pairs())
        if self.kind == "polygons":
            return len(mesh.faces)
        return sum(len(f) for f in mesh.faces)  # loops

    def foreach_get(self, attr, seq):
        mesh = self.owner
        if self.kind == "vertices" and attr == "co":
            flat = [c for v in mesh.verts for c in v]
            values = array("f", flat)
        elif self.kind == "edges" and attr == "vertices":
            values = array("i", [i for pair in mesh.edge_pairs() for i in pair])
        elif self.kind == "loops" and attr == "vertex_index":
            values = array("i", [i for f in mesh.faces for i in f])
        elif self.kind == "polygons" and attr == "loop_start":
            starts, total = [], 0
            for f in mesh.faces:
                starts.append(total)
                total += len(f)
            values = array("i", starts)
        elif self.kind == "polygons" and attr == "loop_total":
            values = array("i", [len(f) for f in mesh.faces])
        else:
            raise AttributeError(attr)
        if len(values) != len(seq):
            raise RuntimeError("foreach_get: sequence length mismatch")
        seq[:] = values


class Mesh(_Base):
    def __init__(self, name, verts, faces):
        self.name = name
        self.verts = [tuple(v) for v in verts]
        self.faces = [tuple(f) for f in faces]
        self.vertices = _Collection(self, "vertices")
        self.edges = _Collection(self, "edges")
        self.polygons = _Collection(self, "polygons")
        self.loops = _Collection(self, "loops")

    def edge_pairs(self):
        """Edges derived from the faces, in a stable order (Blender keeps its own edge order)."""
        return sorted({tuple(sorted((f[i], f[(i + 1) % len(f)]))) for f in self.faces for i in range(len(f))})


def cube_mesh(name="Cube", size=2.0):
    h = size / 2.0
    verts = [(x, y, z) for x in (-h, h) for y in (-h, h) for z in (-h, h)]
    faces = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    return Mesh(name, verts, faces)


class Slot:
    def __init__(self, material):
        self.material = material


class Material:
    def __init__(self, name):
        self.name = name


class Object(_Base):
    def __init__(self, name, data=None, type="MESH"):
        self.name = name
        self.data = data
        self.type = type if data is not None or type != "MESH" else "EMPTY"
        self.parent = None
        self.mode = "OBJECT"
        self.location = [0.0, 0.0, 0.0]
        self.rotation_mode = "XYZ"
        self.rotation_euler = [0.0, 0.0, 0.0]
        self.rotation_quaternion = [1.0, 0.0, 0.0, 0.0]
        self.rotation_axis_angle = [0.0, 0.0, 1.0, 0.0]
        self.scale = [1.0, 1.0, 1.0]
        self.dimensions = [2.0, 2.0, 2.0]
        self.material_slots = []
        self.session_uid = next(_uid)
        self.selected = False

    def select_get(self, view_layer=None):
        return self.selected


class _LayerObjects(list):
    active = None


class ViewLayer:
    def __init__(self, scene):
        self.scene = scene

    @property
    def objects(self):
        layer = _LayerObjects(self.scene.objects)
        layer.active = self.scene.active
        return layer


class Scene:
    def __init__(self, name="Scene"):
        self.name = name
        self.objects = []
        self.active = None
        self.frame_current = 1
        self.view_layers = [ViewLayer(self)]


class OpProperty:
    def __init__(self, identifier, type="FLOAT", is_array=False):
        self.identifier, self.type, self.is_array = identifier, type, is_array


class OpProperties:
    def __init__(self, values, types=None):
        types = types or {}
        self.__dict__.update(values)
        props = [OpProperty("rna_type", "POINTER")]
        for key, value in values.items():
            kind = types.get(key) or ("POINTER" if isinstance(value, OpProperties) else
                                      "BOOLEAN" if isinstance(value, bool) else
                                      "INT" if isinstance(value, int) else
                                      "STRING" if isinstance(value, str) else "FLOAT")
            props.append(OpProperty(key, kind, isinstance(value, (list, tuple))))
        self.bl_rna = types_ns(properties=props)


def types_ns(**kw):
    return types.SimpleNamespace(**kw)


class HistoryOp:
    def __init__(self, bl_idname, name, props):
        self.bl_idname, self.name = bl_idname, name
        self.properties = OpProperties(props)
        self._pointer = next(_pointer)

    def as_pointer(self):
        return self._pointer


class Timers:
    def __init__(self):
        self.registered = {}

    def register(self, func, first_interval=0.0, persistent=False):
        self.registered[func] = first_interval

    def unregister(self, func):
        del self.registered[func]

    def is_registered(self, func):
        return func in self.registered


class Layout:
    """Accepts any layout call and remembers label texts."""

    def __init__(self, texts=None):
        self.texts = texts if texts is not None else []

    def _child(self, *a, **kw):
        return Layout(self.texts)

    row = column = box = split = _child

    def label(self, text="", icon="NONE"):
        self.texts.append(text)

    def operator(self, idname, text="", icon="NONE"):
        self.texts.append("[%s]" % (text or idname))
        return types.SimpleNamespace()

    def prop(self, data, name, **kw):
        self.texts.append("<%s>" % name)

    def separator(self, **kw):
        pass


def make(config_dir, background=False, version=(4, 2, 0)):
    """Build a fresh fake bpy module tree."""
    bpy = types.ModuleType("bpy")
    props = types.ModuleType("bpy.props")
    for name in ("StringProperty", "BoolProperty", "IntProperty", "FloatProperty", "EnumProperty"):
        setattr(props, name, _prop(name))
    bpy.props = props

    bpy.types = types.SimpleNamespace(Operator=Operator, Panel=Panel, AddonPreferences=AddonPreferences,
                                      Object=Object, Mesh=Mesh, STATUSBAR_HT_header=Header,
                                      WindowManager=type("WindowManager", (WindowManager,), {}))
    Header.draw_funcs = []

    registered = []
    addons = {}

    def register_class(cls):
        registered.append(cls)
        if issubclass(cls, AddonPreferences):
            prefs = cls()
            for key, value in cls.__annotations__.items():
                setattr(prefs, key, value.kw.get("default") if isinstance(value, Prop) else None)
            addons[cls.bl_idname] = types.SimpleNamespace(preferences=prefs)

    def unregister_class(cls):
        registered.remove(cls)
        if issubclass(cls, AddonPreferences):
            addons.pop(cls.bl_idname, None)

    bpy.utils = types.SimpleNamespace(register_class=register_class, unregister_class=unregister_class,
                                      user_resource=lambda kind, path="", create=False: str(config_dir),
                                      registered=registered)
    handlers = types.SimpleNamespace(persistent=lambda f: f)
    for name in ("depsgraph_update_post", "undo_post", "redo_post", "load_pre", "save_post"):
        setattr(handlers, name, [])
    bpy.app = types.SimpleNamespace(version=version, version_string="%d.%d.%d" % version,
                                    background=background, timers=Timers(), handlers=handlers,
                                    tempdir=str(config_dir))
    scene = Scene()
    wm = bpy.types.WindowManager()
    bpy.context = types.SimpleNamespace(scene=scene, view_layer=scene.view_layers[0], window_manager=wm,
                                        preferences=types.SimpleNamespace(addons=addons))
    bpy.data = types.SimpleNamespace(filepath="", scenes=[scene])
    bpy.path = types.SimpleNamespace(abspath=lambda p: p[2:] if p.startswith("//") else p)
    opened = []
    bpy.ops = types.SimpleNamespace(wm=types.SimpleNamespace(path_open=lambda filepath="": opened.append(filepath)))
    bpy.opened_paths = opened
    return bpy, props
