"""Behavioral regression tests for 0.2.15 (closing all 5 Codex 0.2.14 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tessera_recorder import replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: mesh.symmetrize includes bisect intersection vertices

def test_symmetrize_crossing_edges_refused_before_call(tmp_path):
    # 1,000 verts + 250,000 crossing edges -> symmetrize bisect adds up to 250,000 intersection verts -> 251,000+ > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 60001)
    wire = _make_obj("CrossWire", verts=1000, edges=250000, polys=0, loops=0, mode="EDIT", scene=scene)
    scene.objects = _ObjList([wire])
    vl = SimpleNamespace(objects=SimpleNamespace(active=wire))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[wire]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(symmetrize=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.symmetrize", "params": {"direction": "NEGATIVE_X"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #2: modifier_move_to_index omitting index defaults to 0

def test_modifier_move_to_index_omitted_defaults_to_zero_and_refused_before_call(tmp_path):
    # Cube + SUBSURF(4) -> TRIANGULATE -> ARRAY(64) -> ARRAY(2): omitted index defaults to 0 -> 295,168 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 60002)
    sub_rna = SimpleNamespace(properties=[
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ])
    tri_rna = SimpleNamespace(properties=[])
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    cube.modifiers = [
        SimpleNamespace(name="Sub", type="SUBSURF", levels=4, render_levels=4, bl_rna=sub_rna),
        SimpleNamespace(name="Tri", type="TRIANGULATE", bl_rna=tri_rna),
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=2, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([cube])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cube))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(modifier_move_to_index=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.modifier_move_to_index", "params": {"modifier": "Tri"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3: use_selected_objects=True projects ALL selected objects together

def test_modifier_add_use_selected_objects_projects_all_selected_refused_before_call(tmp_path):
    # Active 8-vert cube + selected 2,000-vert mesh with ARRAY(64); add ARRAY(count=2 default) with use_selected_objects=True -> 256,016 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 60003)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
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
        "data": {"id": "object.modifier_add", "params": {"type": "ARRAY", "use_selected_objects": True}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #4: non-first object.modifier_apply projects baked base through remaining stack

def test_modifier_apply_non_first_triangulate_refused_before_call(tmp_path):
    # Cube + SUBSURF(4) -> TRIANGULATE -> ARRAY(64) -> ARRAY(2): applying Tri bakes it into base -> 295,168 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 60004)
    sub_rna = SimpleNamespace(properties=[
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ])
    tri_rna = SimpleNamespace(properties=[])
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    cube.modifiers = [
        SimpleNamespace(name="Sub", type="SUBSURF", levels=4, render_levels=4, bl_rna=sub_rna),
        SimpleNamespace(name="Tri", type="TRIANGULATE", bl_rna=tri_rna),
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=2, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([cube])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cube))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(modifier_apply=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.modifier_apply", "params": {"modifier": "Tri"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #5: Non-int modifier setting rejected & failed assignment aborts BEFORE creating B

def test_modifier_string_count_and_failed_setting_abort_before_creating_b(tmp_path):
    # Case A: string count="1" rejected by modifier_problem & estimate_modifier_vertices, AND _apply_modifiers aborts before creating B!
    assert rp.modifier_problem({"name": "A", "type": "ARRAY", "settings": {"count": "1"}}) is not None
    _e, err = rp.estimate_modifier_vertices(1000, [{"name": "A", "type": "ARRAY", "settings": {"count": "1"}}])
    assert err is not None

    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 60005)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj = _make_obj("M", verts=1000, edges=2000, polys=1000, loops=4000, mode="OBJECT", scene=scene)
    created = []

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

    obj.modifiers = _ModList([SimpleNamespace(name="A", type="ARRAY", count=64, bl_rna=arr_rna)])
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
            {"name": "A", "type": "ARRAY", "settings": {"count": "1"}},
            {"name": "B", "type": "ARRAY", "settings": {"count": 64}},
        ])
    assert created == []  # B was NEVER created!

    # Case B: valid integer count=1 fails at runtime (setattr error in _set_setting) -> mid-loop recheck aborts BEFORE creating B!
    class _PropCollection(list):
        def get(self, key, default=None):
            return next((p for p in self if p.identifier == key), default)

    rw_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))

    class _LockedArrayMod:
        name = "A"
        type = "ARRAY"
        bl_rna = rw_rna

        @property
        def count(self):
            return 64

        @count.setter
        def count(self, _val):
            raise RuntimeError("locked by driver")

    obj.modifiers = _ModList([_LockedArrayMod()])
    with pytest.raises(rb.ReplayAbort):
        replayer._apply_modifiers(obj, [
            {"name": "A", "type": "ARRAY", "settings": {"count": 1}},
            {"name": "B", "type": "ARRAY", "settings": {"count": 64}},
        ])
    assert created == []  # B was NEVER created!
