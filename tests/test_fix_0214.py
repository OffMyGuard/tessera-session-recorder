"""Behavioral regression tests for 0.2.14 (closing all 5 Codex 0.2.13 findings)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _extruded_cube_geom, _make_obj, _op_stub, _ObjList, _unit_cube_geom
from tests.test_fix_0213 import _with_edges
from tessera_recorder import blender_scene as bs, explain as ex, replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: Edit Mode wire-mesh duplicate projects full (V,E,F,C) under SUBSURF(4)

def test_edit_mode_duplicate_wire_mesh_subsurf4_refused_before_call(tmp_path):
    # Wire mesh: V=130, E=8385, F=0, C=0 + SUBSURF(4) -> duplicate -> (260, 16770, 0, 0) -> 251,810 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 50001)
    sub_rna = SimpleNamespace(properties=[
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ])
    wire = _make_obj("Wire", verts=130, edges=8385, polys=0, loops=0, mode="EDIT", scene=scene)
    wire.modifiers = [SimpleNamespace(name="Sub", type="SUBSURF", levels=4, render_levels=4, bl_rna=sub_rna)]
    scene.objects = _ObjList([wire])
    vl = SimpleNamespace(objects=SimpleNamespace(active=wire))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[wire]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(duplicate=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.duplicate", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #2: Modifier reordering pre-call budget projection

def test_modifier_move_up_triangulate_above_subsurf_refused_before_call(tmp_path):
    # Cube (8,12,6,24) + SUBSURF(4) -> TRIANGULATE -> ARRAY(64) -> ARRAY(2) = 196,864
    # Moving TRIANGULATE above SUBSURF(4) -> 295,168 > 250,000 -> MUST BE REFUSED BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 50002)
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
        ops=SimpleNamespace(object=SimpleNamespace(modifier_move_up=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.modifier_move_up", "params": {"modifier": "Tri"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3: Primitive segments=0 rejected & clamped against RNA minimum

def test_uv_sphere_zero_segments_rejected_and_clamped_at_cap(tmp_path):
    # operator_problem rejects segments=0 (< minimum 3)
    assert rp.operator_problem("mesh.primitive_uv_sphere_add", {"segments": 0, "ring_count": 3}) is not None

    # Even calling _growth_problem directly clamps segments to >= 3 and refuses when scene is at 250,000!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 50003)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    existing = _make_obj("Full", verts=1000, edges=2000, polys=1000, loops=4000, mode="OBJECT", scene=scene)
    existing.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=50, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=5, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([existing])
    vl = SimpleNamespace(objects=SimpleNamespace(active=existing))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[existing]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(primitive_uv_sphere_add=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    assert replayer._growth_problem("mesh.primitive_uv_sphere_add", {"segments": 0, "ring_count": 3}) is not None
    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.primitive_uv_sphere_add", "params": {"segments": 0, "ring_count": 3}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #4: _apply_modifiers preflights live retained settings

def test_apply_modifiers_preflights_live_retained_settings(tmp_path):
    # Mesh (1,000 verts) already has ARRAY A with count=64; wanted omits A.count & adds ARRAY B(64)
    # Effective stack: 1,000 * 64 * 64 = 4,096,000 > 250,000 -> MUST ABORT BEFORE MUTATING MODIFIERS!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 50004)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj = _make_obj("M", verts=1000, edges=2000, polys=1000, loops=4000, mode="OBJECT", scene=scene)
    mod_a = SimpleNamespace(name="A", type="ARRAY", count=64, bl_rna=arr_rna)

    mutated = []

    class _ModList(list):
        def get(self, name, default=None):
            return next((m for m in self if m.name == name), default)
        def new(self, name, type):
            mutated.append(("new", name, type))
            m = SimpleNamespace(name=name, type=type, count=2, bl_rna=arr_rna)
            self.append(m)
            return m
        def remove(self, m):
            mutated.append(("remove", m.name))
            super().remove(m)

    obj.modifiers = _ModList([mod_a])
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
            {"name": "A", "type": "ARRAY", "settings": {}},
            {"name": "B", "type": "ARRAY", "settings": {"count": 64}},
        ])
    assert mutated == []


# --------------------------------------------------------------------------- #5: explain.py reconciles edge-only mismatches across before/after/snapshot/object_added

def test_explain_reconciles_edge_only_mismatches(tmp_path):
    cube_full = _with_edges(_unit_cube_geom())
    ext_full = _with_edges(_extruded_cube_geom(0.5))
    d0 = bs.geometry_digest(cube_full)
    d1 = bs.geometry_digest(ext_full)
    # Real edge counts: cube=12, extruded=20

    # Case A: after.edges wrong (999 != 20) while vertices, faces, digest all match!
    sdir = tmp_path / "bad_after_edges"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "geometry" / "g0.json").write_text(json.dumps(cube_full), encoding="utf-8")
    (sdir / "geometry" / "g1.json").write_text(json.dumps(ext_full), encoding="utf-8")
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "edges": 12, "faces": 6, "digest": d0, "geometry_file": "geometry/g0.json"}}]
    }), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "e1",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.1, "type": "edit_selection_changed", "actor": "human", "data": {"object": "Cube", "faces": [[1, 1]]}},
        {"seq": 2, "t": 0.2, "type": "operator", "actor": "human",
         "data": {"id": "mesh.extrude_region_move", "active": "Cube",
                  "params": {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}}},
        {"seq": 3, "t": 0.3, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube",
                  "before": {"vertices": 8, "edges": 12, "faces": 6, "digest": d0},
                  "after": {"vertices": 12, "edges": 999, "faces": 10, "digest": d1, "geometry_file": "geometry/g1.json"}}},
        # Subsequent event must see no cached geometry from seq 3!
        {"seq": 4, "t": 0.4, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube",
                  "before": {"vertices": 12, "edges": 20, "faces": 10, "digest": d1},
                  "after": {"vertices": 12, "edges": 20, "faces": 10, "digest": d1, "geometry_file": "geometry/g1.json"}}},
    ]
    (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    trace = ex.explain_session(sdir)
    assert "extrusion_lineage" not in next(s for s in trace["steps"] if s["seq"] == 2)
    assert next(s for s in trace["steps"] if s["seq"] == 3)["mesh_diff"] is None
    assert next(s for s in trace["steps"] if s["seq"] == 4)["mesh_diff"] is None

    # Case B: before.edges wrong (999 != 12) while vertices, faces, digest match!
    sdir2 = tmp_path / "bad_before_edges"
    (sdir2 / "geometry").mkdir(parents=True)
    (sdir2 / "snapshots").mkdir(parents=True)
    (sdir2 / "geometry" / "g0.json").write_text(json.dumps(cube_full), encoding="utf-8")
    (sdir2 / "geometry" / "g1.json").write_text(json.dumps(ext_full), encoding="utf-8")
    (sdir2 / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "edges": 12, "faces": 6, "digest": d0, "geometry_file": "geometry/g0.json"}}]
    }), encoding="utf-8")
    (sdir2 / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "e2",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events2 = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.1, "type": "edit_selection_changed", "actor": "human", "data": {"object": "Cube", "faces": [[1, 1]]}},
        {"seq": 2, "t": 0.2, "type": "operator", "actor": "human",
         "data": {"id": "mesh.extrude_region_move", "active": "Cube",
                  "params": {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}}},
        {"seq": 3, "t": 0.3, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube",
                  "before": {"vertices": 8, "edges": 999, "faces": 6, "digest": d0},
                  "after": {"vertices": 12, "edges": 20, "faces": 10, "digest": d1, "geometry_file": "geometry/g1.json"}}},
    ]
    (sdir2 / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events2) + "\n", encoding="utf-8")
    trace2 = ex.explain_session(sdir2)
    assert "extrusion_lineage" not in next(s for s in trace2["steps"] if s["seq"] == 2)
    assert next(s for s in trace2["steps"] if s["seq"] == 3)["mesh_diff"] is None
