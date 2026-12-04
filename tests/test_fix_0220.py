"""Behavioral regression tests for 0.2.20 (closing both Codex 0.2.19 findings)."""
from __future__ import annotations

from types import SimpleNamespace

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tests.test_fix_0216 import _PropCollection
from tessera_recorder import replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: object.join projects onto unselected objects sharing active mesh

def test_object_join_projects_onto_unselected_shared_mesh_refused_before_call(tmp_path):
    # A and B share an 8-vert mesh with ARRAY(8) each; C has 19,992 verts; select A+C (B unselected) & join -> 320,000 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 92001)
    arr_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    a = _make_obj("A", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    b = _make_obj("B", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    b.data = a.data  # B shares A's mesh datablock!
    c = _make_obj("C", verts=19992, edges=30000, polys=15000, loops=60000, mode="OBJECT", scene=scene)
    a.modifiers = [SimpleNamespace(name="ArrA", type="ARRAY", count=8, bl_rna=arr_rna)]
    b.modifiers = [SimpleNamespace(name="ArrB", type="ARRAY", count=8, bl_rna=arr_rna)]
    a.select_get = lambda view_layer=None: True
    b.select_get = lambda view_layer=None: False  # Unselected surviving sharer!
    c.select_get = lambda view_layer=None: True
    scene.objects = _ObjList([a, b, c])
    vl = SimpleNamespace(objects=SimpleNamespace(active=a))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[a, b, c]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(join=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.join", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #2: mesh.fill with 399 holes under SUBSURF(2) -> ARRAY(10)

def test_mesh_fill_with_holes_under_subsurf_array_refused_before_call(tmp_path):
    # Outer triangle + 399 disjoint triangular holes: V=1,200, E=1,200, F=0, C=0 + SUBSURF(2) -> ARRAY(10)
    # Filled result: 259,540 > 250k -> MUST BE REFUSED BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 92002)
    sub_rna = SimpleNamespace(properties=_PropCollection([
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ]))
    arr_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    holes = _make_obj("Holes", verts=1200, edges=1200, polys=0, loops=0, mode="EDIT", scene=scene)
    holes.modifiers = [
        SimpleNamespace(name="Sub", type="SUBSURF", levels=2, render_levels=2, bl_rna=sub_rna),
        SimpleNamespace(name="Arr", type="ARRAY", count=10, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([holes])
    vl = SimpleNamespace(objects=SimpleNamespace(active=holes))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[holes]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(fill=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.fill", "params": {"use_beauty": False}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
