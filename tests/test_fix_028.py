"""Behavioral regression tests for 0.2.8 (closing all 5 Codex 0.2.7 findings through _operator())."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb


class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


class _RemList(list):
    def remove(self, item, do_unlink=True):
        super().remove(item)


def _make_mesh(verts=8, edges=12, polys=6, loops=24, users=1, materials=None):
    props = {}

    class _Mesh:
        def __init__(self):
            self.vertices = [SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)]
            self.edges = [0] * edges
            self.polygons = [0] * polys
            self.loops = [0] * loops
            self.materials = list(materials or [])
            self.users = users

        def as_pointer(self):
            return id(self)

        def get(self, k, default=None):
            return props.get(k, default)

        def __setitem__(self, k, v):
            props[k] = v

        def __getitem__(self, k):
            return props[k]

    return _Mesh()


def _make_mat(name="Mat", users=1):
    props = {}

    class _Mat:
        def __init__(self):
            self.name = name
            self.users = users

        def as_pointer(self):
            return id(self)

        def get(self, k, default=None):
            return props.get(k, default)

        def __setitem__(self, k, v):
            props[k] = v

    return _Mat()


def _make_obj(name, verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=None, data=None, upd_ret=True):
    if data is None:
        data = _make_mesh(verts=verts, edges=edges, polys=polys, loops=loops)
    obj = SimpleNamespace(
        name=name, type="MESH", mode=mode, data=data, modifiers=[], material_slots=[],
        parent=None, location=(0.0, 0.0, 0.0), rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0),
        users_scene=(scene,) if scene else (), users_collection=(),
        update_from_editmode=lambda: upd_ret,
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: True
    obj.select_set = lambda v, view_layer=None: None
    return obj


def _op_stub(called, ret=None):
    def _fn(*args, **kwargs):
        called.append((args, kwargs))
        return ret if ret is not None else {"FINISHED"}
    _fn.get_rna_type = lambda: SimpleNamespace(properties=[])
    _fn.poll = lambda: True
    return _fn


# --------------------------------------------------------------------------- #1: SCREW -> SUBSURF -> ARRAY(64) -> ARRAY(64)

def test_screw_subsurf_array_edge_topology_refused():
    # Single vertical edge (V=2, E=1, F=0, C=0) + SCREW(16) -> SUBSURF(1) -> ARRAY(64) -> ARRAY(64)
    # Blender produces (32+48+16)*4096 = 393,216 > 250,000 -> MUST BE REFUSED!
    specs = [
        {"name": "Screw", "type": "SCREW", "settings": {"steps": 16, "render_steps": 16, "iterations": 1}},
        {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 1, "render_levels": 1}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 64}},
    ]
    assert rp.modifier_stack_problem(2, specs, limit=250000, base_edges=1, base_faces=0, base_corners=0) is not None


# --------------------------------------------------------------------------- #2: TRIANGLE_FAN cylinder through _operator() refused before _call()

def test_triangle_fan_cylinder_refused_before_call(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9801)
    obj = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="EDIT", scene=scene)
    sub_rna = SimpleNamespace(properties=[
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ])
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj.modifiers = [
        SimpleNamespace(name="Sub", type="SUBSURF", levels=1, render_levels=1, bl_rna=sub_rna),
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=2, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(primitive_cylinder_add=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.primitive_cylinder_add", "params": {"vertices": 256, "end_fill_type": "TRIANGLE_FAN"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3 & #4: Rectangular fill_grid & fill_grid + SUBSURF + ARRAY through _operator()

def test_rectangular_fill_grid_and_fill_grid_with_subsurf_refused_before_call(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9802)
    # #3: Rectangular boundary 100 x 2500 -> V=5200, span=100 -> 101*2501 = 252,601 > 250,000 -> REFUSED!
    rect = _make_obj("Rect", verts=5200, edges=5200, polys=0, loops=0, mode="EDIT", scene=scene)
    scene.objects = _ObjList([rect])
    vl = SimpleNamespace(objects=SimpleNamespace(active=rect))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[rect]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(fill_grid=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 2, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.fill_grid", "params": {"span": 100}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED

    # #4: Square boundary V=800, E=800, F=0, C=0 + fill_grid(span=200) under SUBSURF(1)->ARRAY(3) -> 482k > 250k -> REFUSED!
    sq = _make_obj("Sq", verts=800, edges=800, polys=0, loops=0, mode="EDIT", scene=scene)
    sub_rna = SimpleNamespace(properties=[
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ])
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    sq.modifiers = [
        SimpleNamespace(name="Sub", type="SUBSURF", levels=1, render_levels=1, bl_rna=sub_rna),
        SimpleNamespace(name="A1", type="ARRAY", count=3, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([sq])
    vl.objects.active = sq
    fake_bpy.data.objects = [sq]
    replayer._operator({
        "seq": 3, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.fill_grid", "params": {"span": 200}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #5: update_from_editmode() returning False aborts before _call()

def test_update_from_editmode_false_aborts_before_call(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9803)
    obj = _make_obj("BadSync", verts=8, mode="EDIT", scene=scene, upd_ret=False)
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(subdivide=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl

    with pytest.raises(rb.ReplayAbort, match="returned False"):
        replayer._operator({
            "seq": 4, "type": "operator", "actor": "human", "apply_context": False,
            "data": {"id": "mesh.subdivide", "params": {}},
        })
    assert called == []


# --------------------------------------------------------------------------- Material-bearing repeated-scrub reclamation

def test_material_bearing_operator_mesh_reclaimed_across_repeated_scrubs(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9804)
    scene.collection = SimpleNamespace(
        objects=SimpleNamespace(unlink=lambda o: scene.objects.remove(o) if o in scene.objects else None),
        children=[],
        as_pointer=lambda: 9805,
    )
    class _MeshStore(_RemList):
        def remove(self, mesh, do_unlink=True):
            super().remove(mesh)
            for mt in mesh.materials:
                mt.users = 0

    meshes = _MeshStore()
    mats = _RemList()
    vl = SimpleNamespace(objects=SimpleNamespace(active=None))

    def _run_scrub():
        mat = _make_mat(f"ReplayMat_{len(mats)}", users=1)
        mat[rb.REPLAY_MAT_MARK] = 1
        mats.append(mat)
        m = _make_mesh(verts=8, users=1, materials=[mat])
        o = _make_obj("Cube", mode="OBJECT", scene=scene, data=m)

        def _add(*a, **kw):
            meshes.append(m)
            scene.objects.append(o)
            vl.objects.active = o
            return {"FINISHED"}
        _add.get_rna_type = lambda: SimpleNamespace(properties=[])
        _add.poll = lambda: True

        class _ObjStore(list):
            def remove(self, obj, do_unlink=True):
                if obj in scene.objects:
                    scene.objects.remove(obj)
                obj.data.users = 0

            def __iter__(self):
                return iter(scene.objects)

        fake_bpy = SimpleNamespace(
            data=SimpleNamespace(
                scenes=[scene],
                objects=_ObjStore(),
                meshes=meshes,
                materials=mats,
            ),
            context=SimpleNamespace(scene=scene, view_layer=vl),
            ops=SimpleNamespace(mesh=SimpleNamespace(primitive_cube_add=_add)),
            app=SimpleNamespace(background=True),
        )
        sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
        replayer = rb.BlenderReplayer(fake_bpy, sess)
        replayer.scene = scene
        replayer.view_layer = vl
        replayer._operator({
            "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
            "data": {"id": "mesh.primitive_cube_add", "params": {}},
        })
        assert bool(m.get(rb.REPLAY_MESH_MARK)) is True
        replayer._clear()

    for _ in range(3):
        _run_scrub()
    assert len(meshes) == 0
    assert len(mats) == 0
