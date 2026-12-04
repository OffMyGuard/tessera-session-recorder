"""Behavioral regression tests for 0.2.16 (closing all 5 Codex 0.2.15 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tessera_recorder import replay as rp, replay_blender as rb


class _PropCollection(list):
    def get(self, key, default=None):
        return next((p for p in self if p.identifier == key), default)


# --------------------------------------------------------------------------- #1: MIRROR with use_bisect_axis

def test_mirror_bisect_axis_crossing_edges_refused():
    # 1,000 verts + 250,000 crossing edges, MIRROR X + bisect X -> 2*(1000+250000) = 502,000 > 250k!
    spec = {
        "name": "Mir", "type": "MIRROR",
        "settings": {"use_axis": [True, False, False], "use_bisect_axis": [True, False, False]},
    }
    est, err = rp.estimate_modifier_vertices(
        1000, [spec], limit=250000, base_edges=250000, base_faces=0, base_corners=0,
    )
    assert est >= 501000 and err is not None


# --------------------------------------------------------------------------- #2: use_selected_objects=1 (int) projects all selected objects

def test_modifier_add_use_selected_objects_int_1_refused_before_call(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 70001)
    arr_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    other = _make_obj("Other", verts=2000, edges=4000, polys=2000, loops=8000, mode="OBJECT", scene=scene)
    other.modifiers = [SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna)]
    cube.select_get = lambda view_layer=None: True
    other.select_get = lambda view_layer=None: True
    scene.objects = _ObjList([cube, other])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cube))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube, other]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(modifier_add=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.modifier_add", "params": {"type": "ARRAY", "use_selected_objects": 1}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
    # Also verify linked=1 is caught by _LINKING_PARAMS!
    assert rp.operator_problem("object.duplicate_move", {"OBJECT_OT_duplicate": {"linked": 1}}) is not None


# --------------------------------------------------------------------------- #3: Preceding refused modifier does not corrupt failed-setting recheck

def test_failed_setting_with_preceding_refused_modifier_aborts_before_creating_b(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 70002)
    rw_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    obj = _make_obj("M", verts=1000, edges=2000, polys=1000, loops=4000, mode="OBJECT", scene=scene)
    created = []

    class _ModList(list):
        def get(self, name, default=None):
            return next((m for m in self if m.name == name), default)
        def new(self, name, type):
            created.append(name)
            m = SimpleNamespace(name=name, type=type, count=2, bl_rna=rw_rna)
            self.append(m)
            return m
        def remove(self, m):
            super().remove(m)
        def move(self, src, dst):
            item = self.pop(src)
            self.insert(dst, item)

    class _LockedArray:
        name = "A"
        type = "ARRAY"
        bl_rna = rw_rna
        @property
        def count(self):
            return 64
        @count.setter
        def count(self, _v):
            raise RuntimeError("locked")

    obj.modifiers = _ModList([_LockedArray()])
    scene.objects = _ObjList([obj])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=SimpleNamespace(objects=SimpleNamespace(active=obj))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene

    with pytest.raises(rb.ReplayAbort):
        replayer._apply_modifiers(obj, [
            {"name": "Ignored", "type": "BOOLEAN", "settings": {}},
            {"name": "A", "type": "ARRAY", "settings": {"count": 1}},
            {"name": "B", "type": "ARRAY", "settings": {"count": 64}},
        ])
    assert created == []  # B was NEVER created!


# --------------------------------------------------------------------------- #4: Failed-setting recheck models pending modifier reordering

def test_failed_setting_recheck_models_pending_reordering_before_moving_or_creating(tmp_path):
    # Cube live: A(2) -> Sub(4) -> Tri; wanted: A(1) -> Tri -> Sub -> B(64)
    # A(1) fails leaving A=2; ordered projection A(2) -> Tri -> Sub(4) -> B(64) = 295,168 > 250k -> abort BEFORE moving Tri or creating B!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 70003)
    arr_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    sub_rna = SimpleNamespace(properties=_PropCollection([
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ]))
    tri_rna = SimpleNamespace(properties=_PropCollection([]))
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    created = []
    moved = []

    class _ModList(list):
        def get(self, name, default=None):
            return next((m for m in self if m.name == name), default)
        def new(self, name, type):
            created.append(name)
            m = SimpleNamespace(name=name, type=type, count=2, bl_rna=arr_rna)
            self.append(m)
            return m
        def remove(self, m):
            super().remove(m)
        def move(self, src, dst):
            moved.append((src, dst))
            item = self.pop(src)
            self.insert(dst, item)

    class _LockedA2:
        name = "A"
        type = "ARRAY"
        bl_rna = arr_rna
        @property
        def count(self):
            return 2
        @count.setter
        def count(self, _v):
            raise RuntimeError("locked")

    cube.modifiers = _ModList([
        _LockedA2(),
        SimpleNamespace(name="Sub", type="SUBSURF", levels=4, render_levels=4, bl_rna=sub_rna),
        SimpleNamespace(name="Tri", type="TRIANGULATE", bl_rna=tri_rna),
    ])
    scene.objects = _ObjList([cube])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube]),
        context=SimpleNamespace(scene=scene, view_layer=SimpleNamespace(objects=SimpleNamespace(active=cube))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene

    with pytest.raises(rb.ReplayAbort):
        replayer._apply_modifiers(cube, [
            {"name": "A", "type": "ARRAY", "settings": {"count": 1}},
            {"name": "Tri", "type": "TRIANGULATE", "settings": {}},
            {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 4, "render_levels": 4}},
            {"name": "B", "type": "ARRAY", "settings": {"count": 64}},
        ])
    assert created == [] and moved == []  # Neither moved Tri nor created B!


# --------------------------------------------------------------------------- #5: mesh.separate growth projection refused before _call()

def test_mesh_separate_128k_verts_refused_before_call(tmp_path):
    # 16,000 disconnected cubes = 128,000 verts; separating top/bottom faces -> 256,000 verts > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 70004)
    cubes = _make_obj("Cubes", verts=128000, edges=192000, polys=96000, loops=384000, mode="EDIT", scene=scene)
    scene.objects = _ObjList([cubes])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cubes))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cubes]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(separate=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.separate", "params": {"type": "SELECTED"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
